import json
import unittest
from contextlib import nullcontext, redirect_stdout
from datetime import date, timedelta
from functools import partial
from io import StringIO
from unittest.mock import Mock, patch

import httpx

from dialogue import Dialogue
from gigachat_parser import GigaChatParser, ModelError, configured_parser
from main import check_model


def completion(fields, reason='stop'):
    return httpx.Response(200, request=httpx.Request('POST', 'https://foundation-models.api.cloud.ru/v1/chat/completions'),
                          json={'choices': [{'finish_reason': reason, 'message': {'content': json.dumps(fields)}}]})


class GigaChatParserTests(unittest.TestCase):
    def test_model_check_reports_missing_and_incorrect_fields(self):
        parser = Mock(return_value={'loaders': 1, 'unloaders': 1, 'hour': '10:00'})
        with patch('main.configured_parser', return_value=nullcontext(parser)):
            with self.assertRaises(ModelError) as raised:
                check_model()
        error = str(raised.exception)
        self.assertIn('pickup', error)
        self.assertIn('loaders=1, ожидалось 0', error)

    def test_model_check_uses_an_explicit_synthetic_sample(self):
        def parse(message, today):
            day = (today + timedelta(days=7)).isoformat()
            self.assertIn(day, message)
            self.assertIn('10:00', message)
            return {'pickup': 'Лесная, 12', 'dropoff': 'Мира, 7', 'day': day,
                    'hour': '10:00', 'cargo': 'диван и 12 коробок', 'loaders': 0, 'unloaders': 1}

        parser = Mock(side_effect=parse, model='fixture-model')
        with patch('main.configured_parser', return_value=nullcontext(parser)), redirect_stdout(StringIO()) as output:
            self.assertEqual(check_model(), 0)
        self.assertIn('fixture-model', output.getvalue())

    def test_extracts_only_order_fields_from_structured_response(self):
        client = Mock()
        client.post.return_value = completion({'loaders': 0, 'unloaders': 1, 'day': None, 'advance': 1})
        parser = GigaChatParser(client, 'GigaChat/GigaChat-4-708B-A41')

        self.assertEqual(parser('Один грузчик только на разгрузку', date(2026, 12, 5)),
                         {'loaders': 0, 'unloaders': 1})
        request = client.post.call_args.kwargs['json']
        self.assertEqual(request['model'], 'GigaChat/GigaChat-4-708B-A41')
        self.assertIn('2026-12-05', request['messages'][0]['content'])
        self.assertEqual(request['response_format']['type'], 'json_schema')
        self.assertNotIn('advance', request['response_format']['json_schema']['schema']['properties'])

    def test_parse_error_blocks_consent_until_correction_is_parsed(self):
        client = Mock()
        client.post.side_effect = [
            completion({'pickup': 'Лесная', 'dropoff': 'Мира', 'day': '2099-12-08',
                        'hour': '10:00', 'cargo': 'диван', 'loaders': 0, 'unloaders': 1}),
            completion({'unloaders': 2}, reason='length'),
            completion({'unloaders': 'много'}),
            completion({'unloaders': 2}),
        ]
        payments = Mock()
        payments.create.return_value = 'https://example.org/pay'
        dialogue = Dialogue(payments, GigaChatParser(client))

        self.assertIn('4 000', dialogue.message('Заявка на переезд'))
        self.assertIn('GigaChat', dialogue.message('Теперь два грузчика'))
        self.assertIn('GigaChat', dialogue.message('Теперь два грузчика'))
        self.assertIn('уточним заявку', dialogue.message('да'))
        payments.create.assert_not_called()
        self.assertIn('4 800', dialogue.message('Теперь два грузчика'))
        self.assertIn('https://example.org/pay', dialogue.message('да'))
        payments.create.assert_called_once_with(dialogue.quote)
        self.assertEqual(client.post.call_count, 4)

    def test_provider_error_does_not_expose_provider_details(self):
        client = Mock()
        client.post.side_effect = httpx.ConnectError('sensitive provider detail')
        with self.assertRaisesRegex(ModelError, 'GigaChat') as raised:
            GigaChatParser(client)('Перевезти стул', date(2026, 12, 5))
        self.assertNotIn('sensitive provider detail', str(raised.exception))

    def test_dns_failure_is_reported_separately_from_authorization(self):
        client = Mock()
        client.post.side_effect = httpx.ConnectError('[Errno 11001] getaddrinfo failed')
        with self.assertRaisesRegex(ModelError, 'DNS.*foundation-models.api.cloud.ru'):
            GigaChatParser(client)('Перевезти стул', date(2026, 12, 5))

    def test_explicit_tariff_options_survive_model_parsing(self):
        client = Mock()
        client.post.return_value = completion({'cargo': 'шкаф'})
        result = GigaChatParser(client)('шкаф; зона: пригород; габариты: 350×180×170', date(2026, 12, 5))
        self.assertEqual(result, {'cargo': 'шкаф', 'zone': 'suburb', 'dimensions_cm': [350, 180, 170]})

    def test_cloud_request_uses_bearer_key_with_dot_and_sends_schema(self):
        calls = []

        def respond(request):
            calls.append(str(request.url))
            self.assertEqual(request.headers['Authorization'], 'Bearer fixture.key')
            data = json.loads(request.content)
            self.assertEqual(data['model'], 'GigaChat/GigaChat-4-708B-A41')
            schema = data['response_format']['json_schema']['schema']
            self.assertEqual(schema['properties']['unloaders']['anyOf'][0]['type'], 'integer')
            return httpx.Response(200, json={
                'model': 'GigaChat/GigaChat-4-708B-A41', 'created': 1, 'object': 'chat.completion',
                'choices': [{'index': 0, 'finish_reason': 'stop', 'message': {
                    'role': 'assistant', 'content': json.dumps({'loaders': 0, 'unloaders': 1}),
                }}], 'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15},
            })

        client = partial(httpx.Client, transport=httpx.MockTransport(respond))
        with patch.dict('os.environ', {'GIGACHAT_API_KEY': 'fixture.key'}, clear=True), patch('httpx.Client', client):
            with configured_parser(required=True) as parser:
                for message in ('Только на разгрузке нужен грузчик', 'Один на разгрузке, сами погрузим'):
                    self.assertEqual(parser(message, date(2026, 12, 5)), {'loaders': 0, 'unloaders': 1})
        self.assertEqual(calls, ['https://foundation-models.api.cloud.ru/v1/chat/completions'] * 2)
