import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from payments import Payments, Quote
from yookassa import YooKassa


class YooKassaTransportTests(unittest.TestCase):
    def test_rest_parses_checkout_link_and_description_for_recovery(self):
        payload = {'id': 'test-payment', 'amount': {'value': '1000.00', 'currency': 'RUB'},
                   'status': 'pending', 'test': True, 'description': 'Аванс за перевозку order / 1',
                   'confirmation': {'type': 'redirect', 'confirmation_url': 'https://example.org/pay'}}
        response = io.BytesIO(json.dumps(payload).encode())
        with patch('yookassa.urlopen', return_value=response):
            payment = YooKassa(None, '1', 'test_fixture').verify('test-payment')
        self.assertEqual(payment.url, 'https://example.org/pay')
        self.assertEqual(payment.description, payload['description'])

    def test_mcp_create_and_status_with_rest_check(self):
        calls = []
        payload = {'id': 'test-payment', 'amount': {'value': '1000.00', 'currency': 'RUB'},
                   'status': 'pending', 'confirmation_url': 'https://example.org/pay'}

        def mcp_response(request):
            self.assertEqual(str(request.url), 'https://mcp.yookassa.ru')
            self.assertEqual(request.headers['Authorization'], 'Bearer fixture-token')
            message = json.loads(request.content)
            method = message['method']
            if method == 'initialize':
                result = {'protocolVersion': message['params']['protocolVersion'], 'capabilities': {'tools': {}},
                          'serverInfo': {'name': 'fixture', 'version': '1'}}
            elif method == 'notifications/initialized':
                return httpx.Response(202)
            elif method == 'tools/list':
                calls.append(method)
                result = {'tools': [{'name': name, 'inputSchema': {'type': 'object'}}
                                    for name in ('create_payment', 'get_payment')]}
            else:
                self.assertEqual(method, 'tools/call')
                name = message['params']['name']
                calls.append(name)
                arguments = message['params']['arguments']
                if name == 'create_payment':
                    self.assertEqual(arguments['amount'], payload['amount'])
                    result = {'content': [], 'structuredContent': payload}
                else:
                    self.assertEqual(arguments, {'id': 'test-payment'})
                    result = {'content': [{'type': 'text', 'text': json.dumps(payload)}]}
            return httpx.Response(200, json={'jsonrpc': '2.0', 'id': message['id'], 'result': result})

        def rest_response(request, timeout):
            calls.append('REST GET')
            self.assertEqual(request.full_url, 'https://api.yookassa.ru/v3/payments/test-payment')
            self.assertEqual(request.get_header('Authorization'), 'Basic MTp0ZXN0X2ZpeHR1cmU=')
            return io.BytesIO(json.dumps(dict(payload, test=True)).encode())

        class MockClient(httpx.AsyncClient):
            def __init__(self, **kwargs):
                super().__init__(transport=httpx.MockTransport(mcp_response), **kwargs)

        with TemporaryDirectory() as folder, patch('httpx.AsyncClient', MockClient), patch('yookassa.urlopen', rest_response):
            self.assertEqual(YooKassa('fixture-token').check_tools(), ['create_payment', 'get_payment'])
            gateway = YooKassa('fixture-token', '1', 'test_fixture')
            with self.assertLogs('yookassa', 'INFO') as log:
                payments = Payments(Path(folder) / 'payments.sqlite3', gateway)
                self.assertEqual(payments.create(Quote('order', 1, 400_000, 100_000)), 'https://example.org/pay')
                self.assertEqual(gateway.read('test-payment').status, 'pending')
        self.assertEqual(calls, ['tools/list', 'tools/list', 'create_payment', 'REST GET', 'tools/list', 'get_payment'])
        self.assertEqual(log.output, ['INFO:yookassa:MCP create_payment: pending',
                                      'INFO:yookassa:REST GET платежа: pending',
                                      'INFO:yookassa:MCP get_payment: pending'])
