import argparse
import json
import logging
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from secrets import compare_digest
from tempfile import TemporaryDirectory

from dialogue import FIELDS, MOSCOW, Dialogue, ModelError
from gigachat_parser import configured_parser
from payments import PaymentError, Payments
from yookassa import DemoGateway, YooKassa


EXAMPLE = ('В субботу к десяти перевезти разобранный диван и 12 коробок с Лесной на Мира. '
           'Погрузим сами, на разгрузке нужен один человек')


def webhook_app(payments, secret):
    from flask import Flask, request

    app = Flask(__name__)
    app.config['MAX_CONTENT_LENGTH'] = 16_384

    @app.post('/webhook/<token>')
    def webhook(token):
        if not compare_digest(token.encode(), secret.encode()):
            return '', 404
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get('object'), dict):
            return '', 400
        if data.get('event') != 'payment.succeeded':
            return '', 200
        payment_id = data['object'].get('id')
        try:
            state = payments.notify(payment_id)
        except (PaymentError, OSError):
            return '', 503
        return '', 200 if state in {'verified', 'canceled'} else 503

    return app


def demo():
    with TemporaryDirectory() as folder:
        gateway = DemoGateway()
        payments = Payments(Path(folder) / 'demo.sqlite3', gateway)
        dialogue = Dialogue(payments)
        for message in (EXAMPLE, 'да', 'я оплатил'):
            print(f'Клиент: {message}\nАгент: {dialogue.message(message)}')
        payment_id = next(iter(gateway.payments))
        gateway.simulate(payment_id)
        payments.notify(payment_id)
        payments.notify(payment_id)
        print(f'Агент: {dialogue.message("статус")}')
        print(f'Учтено авансов: {len(payments.verified())}')


def check_model():
    today = datetime.now(MOSCOW).date()
    day = (today + timedelta(days=7)).isoformat()
    example = (f'Нужен переезд {day} в 10:00 по Москве. Забрать с улицы Лесной, дом 12. '
               'Доставить на улицу Мира, дом 7. Груз: диван и 12 коробок. '
               'На погрузке грузчики не нужны. На разгрузке нужен один грузчик.')
    with configured_parser(required=True) as parser:
        fields = parser(example, today)
        issues = []
        missing = [name for name in FIELDS if name not in fields]
        if missing:
            issues.append(f'Пропущены поля {", ".join(missing)}.')
        expected = {'day': day, 'hour': '10:00', 'loaders': 0, 'unloaders': 1}
        for name, value in expected.items():
            if name in fields and fields[name] != value:
                issues.append(f'{name}={fields[name]}, ожидалось {value}.')
        if issues:
            raise ModelError('GigaChat ответил, но разбор учебной заявки отличается от ожидаемого. ' + ' '.join(issues))
        print(f'{parser.model}: {json.dumps(fields, ensure_ascii=False)}')
    return 0


def live(args):
    names = ('YOOKASSA_MCP_TOKEN', 'YOOKASSA_SHOP_ID', 'YOOKASSA_SECRET_KEY')
    credentials = [os.environ.get(name) for name in names]
    if not all(credentials):
        raise PaymentError(f'Укажите переменные тестового магазина: {", ".join(names)}.')
    if not credentials[2].startswith('test_'):
        raise PaymentError('Укажите API-ключ тестового магазина.')
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    for name in ('httpx', 'mcp', 'werkzeug'):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    gateway = YooKassa(*credentials)
    if args.mode == 'check':
        print(', '.join(gateway.check_tools()))
        return 0
    payments = Payments(args.db, gateway)
    if args.mode == 'reconcile':
        result = payments.reconcile()
        print(json.dumps(result))
        return int('error' in result.values())
    if args.mode == 'webhook':
        secret = os.environ.get('YOOKASSA_WEBHOOK_SECRET', '')
        if len(secret) < 24 or not all(char.isascii() and (char.isalnum() or char in '_-') for char in secret):
            raise PaymentError('Задайте YOOKASSA_WEBHOOK_SECRET длиной от 24 символов из A–Z, a–z, 0–9, _ и -.')
        webhook_app(payments, secret).run(host='127.0.0.1', port=args.port)
        return 0
    with configured_parser() as parser:
        dialogue = Dialogue(payments, parser)
        print('Опишите переезд. Для выхода введите /выход.')
        try:
            while (message := input('Клиент: ').strip()) != '/выход':
                if message:
                    print(f'Агент: {dialogue.message(message)}')
        except (EOFError, KeyboardInterrupt):
            print()
    return 0


def main():
    parser = argparse.ArgumentParser(description='Прототип диспетчера грузоперевозок')
    parser.add_argument('mode', choices=('demo', 'chat', 'check', 'model-check', 'webhook', 'reconcile'),
                        nargs='?', default='demo')
    parser.add_argument('--db', type=Path, default=Path('payments.sqlite3'))
    parser.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    if args.mode == 'demo':
        demo()
        return 0
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).with_name('.env'), interpolate=False)
    try:
        return check_model() if args.mode == 'model-check' else live(args)
    except (ModelError, PaymentError) as exc:
        parser.exit(1, f'{exc}\n')


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding='utf-8')
    raise SystemExit(main())
