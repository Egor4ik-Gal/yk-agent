import re
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from dialogue import MOSCOW
from web_ui import create_app, rubles


class WebUITests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'web.sqlite3'
        self.now = datetime(2099, 1, 1, 8, tzinfo=MOSCOW)
        self.app = self.new_app()
        self.customer = self.app.test_client()
        self.customer.get('/')

    def new_app(self):
        return create_app(self.path, 'test-dispatcher-pass', clock=lambda: self.now)

    def post(self, client, path, **data):
        with client.session_transaction() as session:
            data['csrf'] = session['csrf']
        return client.post(path, data=data, follow_redirects=True)

    def quote(self, client):
        return self.post(client, '/chat/message', text=(
            '2099-01-02 10:00; погрузка: Лесная; разгрузка: Мира; груз: диван; '
            'погрузим сами, один грузчик только на разгрузке'))

    def confirm(self, client):
        return self.post(client, '/chat/confirm', version=1)

    def test_checkout_restores_schedule_and_amount_after_restart(self):
        self.assertIn('4 000 ₽', self.quote(self.customer).get_data(as_text=True))
        accepted = self.confirm(self.customer).get_data(as_text=True)
        checkout = re.search(r'href="(/checkout/[a-f0-9]+)"', accepted)[1]
        self.assertEqual(self.app.test_client().get(checkout).status_code, 404)
        self.post(self.customer, checkout, result='on_time')
        self.post(self.customer, checkout, result='on_time')
        status = self.customer.get('/').get_data(as_text=True)
        self.assertIn('Бронь подтверждена', status)
        self.assertIn('3 000 ₽', status)
        restarted = self.new_app().test_client()
        cookie = self.customer.get_cookie('session')
        restarted.set_cookie('session', cookie.value)
        restored = restarted.get('/').get_data(as_text=True).split('aria-label="Состояние заявки"', 1)[1]
        for value in ('Бронь подтверждена', '2 января, 10:00 МСК', '1 000 ₽', '3 000 ₽'):
            self.assertIn(value, restored)

    def test_late_payment_new_slot_and_dispatcher_login(self):
        self.quote(self.customer)
        checkout = re.search(r'href="(/checkout/[a-f0-9]+)"', self.confirm(self.customer).get_data(as_text=True))[1]
        page = self.post(self.customer, checkout, result='late').get_data(as_text=True)
        offer = re.search(r'name="offer" value="([a-f0-9]+)"', page)[1]
        self.assertIn('12:00', page)
        self.assertEqual(self.customer.get('/dispatch').status_code, 302)
        dispatcher = self.app.test_client()
        dispatcher.get('/dispatch/login')
        self.post(dispatcher, '/dispatch/login', password='test-dispatcher-pass')
        schedule = dispatcher.get('/dispatch?day=2099-01-02').get_data(as_text=True)
        exception = schedule.split('id="exceptions-title"', 1)[1].split('</article>', 1)[0]
        for value in ('Резерв истёк', '10:00', '12:00', '1 000 ₽', '3 000 ₽', 'ID платежа demo-'):
            self.assertIn(value, exception)
        self.assertEqual(self.post(self.customer, '/chat/offer', offer='stale', decision='accept').status_code, 409)
        self.assertIn('Бронь подтверждена', self.post(self.customer, '/chat/offer', offer=offer, decision='accept').get_data(as_text=True))
        self.assertEqual(self.post(self.customer, '/chat/offer', offer=offer, decision='accept').status_code, 409)

    def test_post_requires_csrf_and_never_reveals_another_order(self):
        self.quote(self.customer)
        other = self.app.test_client()
        self.assertNotIn('Лесная', other.get('/').get_data(as_text=True))
        self.assertEqual(self.customer.post('/chat/confirm', data={'version': 1}).status_code, 403)
        self.assertEqual(self.post(other, '/chat/confirm', version=1).status_code, 409)

    def test_expired_hold_allows_another_order_to_claim_slot(self):
        self.quote(self.customer)
        self.confirm(self.customer)
        self.now += timedelta(minutes=11)
        other = self.app.test_client()
        other.get('/')
        self.quote(other)
        self.assertEqual(self.confirm(other).status_code, 200)

    def test_refusal_preserves_advance_and_hands_order_to_dispatcher(self):
        self.quote(self.customer)
        checkout = re.search(r'href="(/checkout/[a-f0-9]+)"', self.confirm(self.customer).get_data(as_text=True))[1]
        offer_page = self.post(self.customer, checkout, result='late').get_data(as_text=True)
        offer = re.search(r'name="offer" value="([a-f0-9]+)"', offer_page)[1]
        refused = self.post(self.customer, '/chat/offer', offer=offer, decision='decline').get_data(as_text=True)
        self.assertIn('У диспетчера', refused)
        self.assertIn('1 000 ₽', refused)
        self.assertNotIn('Новое время подачи', refused)

    def test_correcting_time_invalidates_old_quote_consent(self):
        self.quote(self.customer)
        self.post(self.customer, '/chat/message', text='Лучше 14:00').get_data(as_text=True)
        self.assertEqual(self.confirm(self.customer).status_code, 409)
        latest = self.post(self.customer, '/chat/confirm', version=2).get_data(as_text=True)
        self.assertIn('14:00', latest)
        self.assertIn('Перейти к предоплате', latest)

    def test_money_keeps_fractional_rubles(self):
        self.assertEqual(rubles(100001), '1 000,01 ₽')
