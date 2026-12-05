import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from dialogue import Dialogue
from main import webhook_app
from orders import MOSCOW, OrderError, Orders, Pricing
from payments import Payment, Payments
from yookassa import DemoGateway


class OrderTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'orders.sqlite3'
        self.now = datetime(2026, 12, 5, 9, tzinfo=MOSCOW)
        self.gateway = DemoGateway()
        self.payments = Payments(self.path, self.gateway)
        self.orders = self.open_orders()

    def open_orders(self):
        return Orders(self.path, clock=lambda: self.now)

    def fields(self, hour='10:00', day=None):
        return {'pickup': 'Лесная, 1', 'dropoff': 'Мира, 2', 'cargo': 'Диван', 'loaders': 0, 'unloaders': 1,
                'day': (day or self.now.date()).isoformat(), 'hour': hour}

    def start_payment(self, owner, hour='10:00', day=None):
        quote = self.orders.estimate(owner, self.fields(hour, day))
        self.orders.reserve(owner, quote.order_id, quote.version)
        self.payments.create(quote)
        payment_id = list(self.gateway.payments)[-1]
        return quote, payment_id

    def pay(self, payment_id):
        self.gateway.simulate(payment_id)
        self.payments.notify(payment_id)
        self.orders.sync_payments(self.payments)

    def test_simultaneous_reservations_give_one_owner_and_expire_on_restart(self):
        quotes = [self.orders.estimate(owner, self.fields()) for owner in ('alice', 'bob')]
        start = Barrier(2, timeout=5)

        def reserve(owner, quote):
            start.wait()
            try:
                self.orders.reserve(owner, quote.order_id, quote.version)
            except OrderError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(reserve, ('alice', 'bob'), quotes))
        self.assertEqual(outcomes.count(True), 1)
        winner = outcomes.index(True)
        owner = ('alice', 'bob')[winner]
        quote = quotes[winner]
        self.assertEqual(self.open_orders().get(owner, quote.order_id)['state'], 'reserved')
        self.now += timedelta(minutes=10)
        self.assertEqual(self.open_orders().get(owner, quote.order_id)['state'], 'expired')
        self.assertFalse(any(slot['state'] == 'reserved' for slot in self.orders.schedule(self.now.date())))

    def test_verified_webhook_retry_books_and_consumes_one_advance(self):
        quote, payment_id = self.start_payment('alice')
        self.gateway.simulate(payment_id)
        client = webhook_app(Payments(self.path, self.gateway), 'local-secret', self.open_orders()).test_client()
        notice = {'event': 'payment.succeeded', 'object': {'id': payment_id}}
        for _ in range(2):
            self.assertEqual(client.post('/webhook/local-secret', json=notice).status_code, 200)
        restarted = self.open_orders()
        saved = restarted.get('alice', quote.order_id)
        self.assertEqual((saved['state'], saved['paid'], saved['balance']), ('confirmed', 100_000, 300_000))
        self.assertEqual(saved['booked_start'], '2026-12-05T10:00+03:00')
        self.assertEqual([event['event'] for event in restarted.history('alice', quote.order_id)].count('booked'), 1)
        self.assertEqual(len([s for s in restarted.schedule(self.now.date()) if s['state'] == 'confirmed']), 1)
        with self.assertRaises(OrderError):
            restarted.get('bob', quote.order_id)

    def test_on_restart_replays_verified_payment_not_yet_applied_to_order(self):
        quote, payment_id = self.start_payment('alice')
        self.gateway.simulate(payment_id)
        self.assertEqual(self.payments.notify(payment_id), 'verified')
        self.assertEqual(self.orders.get('alice', quote.order_id)['state'], 'reserved')
        restarted = self.open_orders()
        restarted.sync_payments(Payments(self.path, self.gateway))
        self.assertEqual(restarted.get('alice', quote.order_id)['state'], 'confirmed')

    def test_late_payment_keeps_existing_booking_and_rejects_stale_consent(self):
        original, advance_id = self.start_payment('alice')
        self.now += timedelta(minutes=11)
        other, other_id = self.start_payment('bob')
        self.pay(other_id)
        self.pay(advance_id)
        self.orders = self.open_orders()
        first = self.orders.get('alice', original.order_id)
        self.assertEqual((first['state'], first['proposed_start']), ('awaiting_transfer', '2026-12-05T12:00+03:00'))
        self.assertEqual(first['paid'], 100_000)
        with self.assertRaises(OrderError):
            self.orders.respond_to_transfer('bob', original.order_id, first['proposal_version'], accept=True)
        _, third_id = self.start_payment('carol', '12:00')
        self.pay(third_id)
        replacement = self.orders.respond_to_transfer('alice', original.order_id, first['proposal_version'], accept=True)
        self.assertEqual(replacement['proposed_start'], '2026-12-05T14:00+03:00')
        self.assertEqual(self.orders.respond_to_transfer('alice', original.order_id, first['proposal_version'], accept=True),
                         replacement)
        resumed = Dialogue(self.payments, clock=lambda: self.now, orders=self.orders,
                           owner_id='alice', order_id=original.order_id)
        self.assertIn('14:00', resumed.message('статус'))
        self.assertIn('Бронь подтверждена', resumed.message(f'да {replacement["proposal_version"]}'))
        self.assertIn('Бронь подтверждена', resumed.message(f'да {replacement["proposal_version"]}'))
        final = self.orders.get('alice', original.order_id)
        self.assertEqual((final['payment_id'], final['balance'], final['booked_start']),
                         (advance_id, 300_000, '2026-12-05T14:00+03:00'))
        self.assertEqual(self.orders.get('bob', other.order_id)['booked_start'], '2026-12-05T10:00+03:00')
        self.assertEqual(len(self.gateway.payments), 3)
        self.assertEqual([event['event'] for event in self.orders.history('alice', original.order_id)].count('booked'), 1)

    def test_declined_transfer_dispatches_one_task_with_payment(self):
        original, advance_id = self.start_payment('alice')
        self.now += timedelta(minutes=11)
        _, other_id = self.start_payment('bob')
        self.pay(other_id)
        self.pay(advance_id)
        proposal = self.orders.get('alice', original.order_id)
        for _ in range(2):
            state = self.orders.respond_to_transfer('alice', original.order_id, proposal['proposal_version'], accept=False)
            self.assertEqual(state['state'], 'needs_dispatch')
        task, = self.open_orders().exceptions()
        self.assertEqual((task['reason'], task['payment_id'], task['advance']), ('transfer_declined', advance_id, 100_000))

    def test_no_alternative_in_horizon_dispatches_paid_order(self):
        day = self.now.date() + timedelta(days=13)
        original, advance_id = self.start_payment('alice', '20:00', day)
        self.now += timedelta(minutes=11)
        _, other_id = self.start_payment('bob', '20:00', day)
        self.pay(other_id)
        self.pay(advance_id)
        self.assertEqual(self.orders.get('alice', original.order_id)['state'], 'needs_dispatch')
        task, = self.orders.exceptions()
        self.assertEqual((task['reason'], task['payment_id']), ('no_alternative', advance_id))

    def test_rest_mismatch_creates_one_dispatch_task_and_never_books(self):
        quote, payment_id = self.start_payment('alice')
        client = webhook_app(self.payments, 'local-secret', self.orders).test_client()
        notice = {'event': 'payment.succeeded', 'object': {'id': payment_id}}
        mismatch = Payment(payment_id, 'succeeded', 500, 'RUB', test=True)
        with patch.object(self.gateway, 'verify', return_value=mismatch):
            for _ in range(2):
                self.assertEqual(client.post('/webhook/local-secret', json=notice).status_code, 503)
        task, = self.open_orders().exceptions()
        self.assertEqual((task['reason'], task['payment_id'], task['advance']), ('payment_mismatch', payment_id, 500))
        self.assertEqual(self.orders.get('alice', quote.order_id)['paid'], 0)
        self.assertEqual(self.orders.get('alice', quote.order_id)['state'], 'reserved')

    def test_profile_quotes_versions_and_fits_vehicle(self):
        custom = Orders(self.path, Pricing(advance_percent=40), clock=lambda: self.now)
        original = custom.estimate('alice', self.fields())
        self.assertEqual((original.total, original.advance), (400_000, 160_000))
        updated_fields = dict(self.fields(), zone='suburb', dimensions_cm=[350, 180, 170])
        updated = custom.estimate('alice', updated_fields, original.order_id)
        self.assertEqual((updated.version, updated.total, updated.advance), (2, 680_000, 272_000))
        self.assertEqual(custom.get('alice', original.order_id)['vehicle'], 'truck-1')
        with self.assertRaises(OrderError):
            custom.reserve('alice', original.order_id, original.version)
        with self.assertRaises(OrderError):
            custom.estimate('alice', dict(self.fields(), dimensions_cm=[500, 300, 200]))
        with self.assertRaises(OrderError):
            custom.estimate('bob', self.fields(), original.order_id)
