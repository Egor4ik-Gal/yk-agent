import re
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from dialogue import parse_move
from main import webhook_app
from orders import MOSCOW, Orders
from payments import PaymentError, Payments
from web_live import LiveWebStore
from web_ui import create_app
from yookassa import DemoGateway


EXAMPLE = ('2099-01-02 10:00; погрузка: Лесная; разгрузка: Мира; груз: диван; '
           'погрузим сами, один грузчик только на разгрузке')


class LiveWebTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.sessions_path = Path(folder.name) / 'sessions.sqlite3'
        self.path = Path(folder.name) / 'core.sqlite3'
        self.now = datetime(2099, 1, 1, 8, tzinfo=MOSCOW)
        self.gateway = DemoGateway()
        self.payments = Payments(self.path, self.gateway)
        self.orders = Orders(self.path, clock=self.clock)
        self.app = self.make_app()
        self.customer = self.app.test_client()
        self.customer.get('/')

    def clock(self):
        return self.now

    def make_app(self):
        store = LiveWebStore(self.sessions_path, self.orders, self.payments, parse_move, self.clock)
        return create_app(self.sessions_path, 'dispatcher-test', self.clock, store=store)

    def post(self, client, path, **data):
        with client.session_transaction() as session:
            data['csrf'] = session['csrf']
        return client.post(path, data=data, follow_redirects=True)

    def reserve(self, client):
        self.assertIn('4 000 ₽', self.post(client, '/chat/message', text=EXAMPLE).get_data(as_text=True))
        result = self.post(client, '/chat/confirm', version=1)
        self.assertEqual(result.status_code, 200)
        self.assertIn('https://example.invalid/pay/', result.get_data(as_text=True))
        return next(reversed(self.gateway.payments))

    def test_webhook_updates_browser_after_restart_without_second_payment(self):
        payment_id = self.reserve(self.customer)
        self.post(self.customer, '/chat/confirm', version=1)
        self.assertEqual(len(self.gateway.payments), 1)
        self.assertEqual(self.customer.get(f'/checkout/{payment_id}').status_code, 404)
        self.gateway.simulate(payment_id)
        webhook = webhook_app(self.payments, 'test-secret', self.orders).test_client()
        event = {'event': 'payment.succeeded', 'object': {'id': payment_id}}
        for _ in range(2):
            self.assertEqual(webhook.post('/webhook/test-secret', json=event).status_code, 200)
        restarted = self.make_app().test_client()
        restarted.set_cookie('session', self.customer.get_cookie('session').value)
        source = restarted.get('/').get_data(as_text=True)
        for value in ('Бронь подтверждена', '2 января, 10:00 МСК', '1 000 ₽', '3 000 ₽'):
            self.assertIn(value, source)
        self.assertNotIn('Лесная', self.app.test_client().get('/').get_data(as_text=True))
        self.assertEqual(len(self.payments.verified()), 1)

    def test_late_payment_updates_dispatcher_and_reuses_advance(self):
        original = self.reserve(self.customer)
        self.now += timedelta(minutes=11)
        other = self.app.test_client()
        other.get('/')
        competing = self.reserve(other)
        for client, payment_id in ((other, competing), (self.customer, original)):
            self.gateway.simulate(payment_id)
            self.post(client, '/chat/status')
        source = self.customer.get('/').get_data(as_text=True)
        offer = re.search(r'name="offer" value="([0-9]+)"', source)[1]
        self.assertIn('2 января, 12:00 МСК', source)
        self.assertEqual(self.customer.get('/dispatch').status_code, 302)
        dispatcher = self.app.test_client()
        dispatcher.get('/dispatch/login')
        self.post(dispatcher, '/dispatch/login', password='dispatcher-test')
        panel = dispatcher.get('/dispatch?day=2099-01-02').get_data(as_text=True).split('id="exceptions-title"')[1]
        for value in ('10:00', '12:00', original):
            self.assertIn(value, panel)
        self.assertEqual(self.post(self.customer, '/chat/offer', offer=99, decision='accept').status_code, 409)
        self.assertIn('Бронь подтверждена', self.post(self.customer, '/chat/offer', offer=offer,
                                                         decision='accept').get_data(as_text=True))
        self.assertEqual(len(self.gateway.payments), 2)

    def test_expired_reserve_can_recover_an_existing_unchecked_link(self):
        self.post(self.customer, '/chat/message', text=EXAMPLE)
        with patch.object(self.gateway, 'verify', side_effect=PaymentError('Сверка временно недоступна.')):
            result = self.post(self.customer, '/chat/confirm', version=1)
        self.assertEqual(result.status_code, 409)
        self.assertNotIn('https://example.invalid/pay/', result.get_data(as_text=True))
        self.now += timedelta(minutes=11)
        recovered = self.post(self.customer, '/chat/status').get_data(as_text=True)
        self.assertIn('Резерв истёк', recovered)
        self.assertIn('https://example.invalid/pay/', recovered)
        self.assertEqual(len(self.gateway.payments), 1)

    def test_browser_cannot_pay_a_previous_quote_version(self):
        self.post(self.customer, '/chat/message', text=EXAMPLE)
        self.post(self.customer, '/chat/message', text='Лучше в 14:00')
        self.assertEqual(self.post(self.customer, '/chat/confirm', version=1).status_code, 409)
        self.assertEqual(len(self.gateway.payments), 0)
        self.assertEqual(self.post(self.customer, '/chat/confirm', version=2).status_code, 200)
        self.assertEqual(len(self.gateway.payments), 1)

    def test_payment_mismatch_hides_previously_checked_link(self):
        payment_id = self.reserve(self.customer)
        self.gateway.simulate(payment_id)
        mismatch = replace(self.gateway.verify(payment_id), amount=1)
        with patch.object(self.gateway, 'verify', return_value=mismatch):
            self.assertEqual(self.post(self.customer, '/chat/status').status_code, 409)
            page = self.customer.get('/').get_data(as_text=True)
            self.assertIn('Диспетчер сверяет реквизиты', page)
            self.assertNotIn('https://example.invalid/pay/', page)
            self.assertEqual(self.post(self.customer, '/chat/confirm', version=1).status_code, 409)
        self.assertEqual(len(self.gateway.payments), 1)
        self.assertEqual(self.payments.verified(), [])
