import tempfile
import unittest
from pathlib import Path

from dialogue import Dialogue, parse_move
from main import webhook_app
from payments import Payment, PaymentError, Payments, money, payment_description


class Gateway:
    def __init__(self):
        self.created = 0
        self.reads = 0
        self.status = 'pending'
        self.amount = 100_000

    def create(self, quote):
        self.created += 1
        return Payment('payment-1', 'pending', quote.advance, 'RUB', 'https://example.org/pay')

    def read(self, payment_id):
        self.reads += 1
        return self.verify(payment_id)

    def verify(self, payment_id):
        return Payment(payment_id, self.status, self.amount, 'RUB', test=True)


class FirstOrderTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'payments.sqlite3'
        self.gateway = Gateway()
        self.payments = Payments(self.path, self.gateway)
        self.dialogue = Dialogue(self.payments)

    def quote(self):
        return self.dialogue.message('В субботу к десяти перевезти разобранный диван и 12 коробок с Лесной на Мира. Погрузим сами, на разгрузке нужен один человек')

    def test_quote_and_explicit_consent_return_one_link(self):
        self.assertIn('4 000', self.quote())
        self.assertEqual(self.gateway.created, 0)
        self.assertIn('https://example.org/pay', self.dialogue.message('да'))
        self.assertIn('https://example.org/pay', self.dialogue.message('да'))
        self.assertEqual(self.gateway.created, 1)
        self.assertIn('ожида', self.dialogue.message('я оплатил').lower())
        self.assertEqual(self.gateway.reads, 1)

    def test_services_and_correction(self):
        for text in ('погрузим сами, на разгрузке нужен один человек',
                     'один грузчик только на разгрузке', 'без грузчиков при погрузке, на разгрузке 1 грузчик'):
            self.assertEqual(parse_move(text)['unloaders'], 1)
            self.assertEqual(parse_move(text)['loaders'], 0)
        self.quote()
        self.assertIn('4 800', self.dialogue.message('На разгрузке два грузчика'))

    def test_early_webhook_and_duplicate_after_restart(self):
        client = webhook_app(self.payments, 'local-secret').test_client()
        route = '/webhook/local-secret'
        notice = {'event': 'payment.succeeded', 'object': {'id': 'payment-1'}}
        self.assertEqual(client.post(route, json={'event': 'payment.succeeded', 'object': {}}).status_code, 400)
        self.assertEqual(client.post(route, json=notice).status_code, 200)
        self.assertEqual(self.payments.verified(), [])
        self.quote()
        self.dialogue.message('да')
        self.gateway.status = 'succeeded'
        restarted = Payments(self.path, self.gateway)
        self.assertEqual(restarted.reconcile(), {'payment-1': 'verified'})
        self.assertEqual(restarted.notify('payment-1'), 'verified')
        self.assertEqual(len(restarted.verified()), 1)

    def test_wrong_amount_cannot_verify(self):
        self.quote()
        self.dialogue.message('да')
        self.gateway.status = 'succeeded'
        self.gateway.amount = 1
        with self.assertRaises(PaymentError):
            self.payments.notify('payment-1')
        self.assertEqual(self.payments.verified(), [])

    def test_status_rejects_mcp_amount_that_does_not_match_quote(self):
        self.quote()
        self.dialogue.message('да')
        self.gateway.amount = 1
        with self.assertRaises(PaymentError):
            self.payments.status(self.dialogue.quote)
        self.assertEqual(self.payments.verified(), [])

    def test_cancellation_requires_rest_and_survives_restart(self):
        self.quote()
        self.dialogue.message('да')
        quote = self.dialogue.quote
        self.gateway.read = lambda payment_id: Payment(payment_id, 'canceled', quote.advance, 'RUB')
        self.assertEqual(self.payments.status(quote), 'pending')
        self.gateway.status = 'canceled'
        self.assertEqual(self.payments.status(quote), 'canceled')
        self.gateway.read = lambda payment_id: self.fail('Unexpected MCP request after cancellation')
        self.assertEqual(Payments(self.path, self.gateway).status(quote), 'canceled')

    def test_stale_rest_response_keeps_confirmation(self):
        self.quote()
        self.dialogue.message('да')
        pending = self.gateway.verify('payment-1')
        self.gateway.status = 'succeeded'
        self.assertEqual(self.payments.notify(pending.id), 'verified')
        self.assertEqual(self.payments.record_verified_state(pending, pending.id, pending.amount), 'verified')

    def test_rest_outage_preserves_known_payment_id_and_never_recreates(self):
        self.quote()
        verify = self.gateway.verify
        def timeout(payment_id):
            raise TimeoutError
        self.gateway.verify = timeout
        self.assertNotIn('https://', self.dialogue.message('да'))
        self.gateway.verify = verify
        self.assertIn('https://', self.dialogue.message('да'))
        self.assertEqual(self.gateway.created, 1)

    def test_uncertain_creation_cannot_be_retried(self):
        self.quote()
        def timeout(quote):
            self.gateway.created += 1
            raise TimeoutError
        self.gateway.create = timeout
        self.dialogue.message('да')
        self.dialogue.message('да')
        self.assertEqual(self.gateway.created, 1)

    def test_operator_recovers_paid_attempt_after_timeout(self):
        self.quote()
        quote = self.dialogue.quote
        def timeout(quote):
            self.gateway.created += 1
            raise TimeoutError

        self.gateway.create = timeout
        self.dialogue.message('да')
        restarted = Payments(self.path, self.gateway)
        self.gateway.verify = lambda pid: Payment(pid, 'succeeded', quote.advance, 'RUB', test=True,
                                                  description='Другая заявка')
        with self.assertRaises(PaymentError):
            restarted.recover(quote.order_id, quote.version, 'payment-1')
        self.assertEqual(restarted.verified(), [])
        self.gateway.verify = lambda pid: Payment(pid, 'succeeded', quote.advance, 'RUB', test=True,
                                                  description=payment_description(quote.order_id, quote.version))
        self.assertEqual(restarted.recover(quote.order_id, quote.version, 'payment-1'), 'verified')
        self.assertEqual(restarted.recover(quote.order_id, quote.version, 'payment-1'), 'verified')
        self.assertEqual(restarted.verified(), [{'order_id': quote.order_id, 'version': quote.version,
                                                 'payment_id': 'payment-1', 'advance': quote.advance}])
        self.assertEqual(self.gateway.created, 1)

    def test_money_is_parsed_in_kopecks(self):
        self.assertEqual(money('1000.01'), 100_001)
        for value in ('0.001', 'NaN', '-1.00'):
            with self.assertRaises(PaymentError):
                money(value)

    def test_webhook_uses_rest_not_incoming_payload(self):
        self.quote()
        self.dialogue.message('да')
        client = webhook_app(self.payments, 'local-secret').test_client()
        notice = {'event': 'payment.succeeded', 'object': {'id': 'payment-1', 'status': 'succeeded'}}
        self.assertEqual(client.post('/webhook/wrong', json=notice).status_code, 404)
        self.assertEqual(client.post('/webhook/local-secret', json=notice).status_code, 503)
        self.assertEqual(self.payments.verified(), [])
        self.gateway.status = 'succeeded'
        self.assertEqual(client.post('/webhook/local-secret', json=notice).status_code, 200)
        self.assertEqual(len(self.payments.verified()), 1)
