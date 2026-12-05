import argparse
import json
import logging
import os
import sqlite3
import sys
from pathlib import Path
from secrets import compare_digest
from tempfile import TemporaryDirectory

from dialogue import Dialogue, ModelParser, parse_move
from payments import PAYMENT_ID, PaymentError, Payments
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
        if not isinstance(payment_id, str) or not PAYMENT_ID.fullmatch(payment_id):
            return '', 400
        try:
            state = payments.notify(payment_id)
        except (PaymentError, OSError, sqlite3.Error):
            return '', 503
        return '', 200 if state in {'queued', 'verified', 'canceled'} else 503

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


def live(args):
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).with_name('.env'), interpolate=False)
    token = os.environ.get('YOOKASSA_MCP_TOKEN')
    if args.mode in {'check', 'chat'} and not token:
        raise PaymentError('Укажите YOOKASSA_MCP_TOKEN.')
    logging.basicConfig(level=logging.INFO, format='%(message)s')
    for name in ('httpx', 'mcp', 'werkzeug'):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    if args.mode == 'check':
        print(', '.join(YooKassa(token).check_tools()))
        return 0
    shop_id = os.environ.get('YOOKASSA_SHOP_ID', '')
    secret_key = os.environ.get('YOOKASSA_SECRET_KEY', '')
    if not shop_id or not secret_key.startswith('test_'):
        raise PaymentError('Укажите YOOKASSA_SHOP_ID и YOOKASSA_SECRET_KEY тестового магазина.')
    gateway = YooKassa(token, shop_id, secret_key)
    payments = Payments(args.db, gateway)
    if args.mode == 'reconcile':
        result = payments.reconcile()
        print(json.dumps(result))
        return int('error' in result.values())
    if args.mode == 'recover':
        print(payments.recover(args.order_id, args.version, args.payment_id))
        return 0
    if args.mode == 'webhook':
        secret = os.environ.get('YOOKASSA_WEBHOOK_SECRET', '')
        if len(secret) < 24 or not all(char.isascii() and (char.isalnum() or char in '_-') for char in secret):
            raise PaymentError('Задайте YOOKASSA_WEBHOOK_SECRET длиной от 24 символов из A–Z, a–z, 0–9, _ и -.')
        webhook_app(payments, secret).run(host='127.0.0.1', port=args.port)
        return 0
    key, model = os.environ.get('OPENAI_API_KEY'), os.environ.get('OPENAI_MODEL')
    if bool(key) != bool(model):
        raise PaymentError('Для модели укажите обе переменные OPENAI_API_KEY и OPENAI_MODEL.')
    dialogue = Dialogue(payments, ModelParser(model, key) if key else parse_move)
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
    parser.add_argument('mode', choices=('demo', 'chat', 'check', 'webhook', 'reconcile', 'recover'),
                        nargs='?', default='demo')
    parser.add_argument('--db', type=Path, default=Path('payments.sqlite3'))
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--order-id')
    parser.add_argument('--version', type=int)
    parser.add_argument('--payment-id')
    args = parser.parse_args()
    if args.mode == 'recover' and (not args.order_id or not args.version or args.version < 1 or not args.payment_id):
        parser.error('Для recover укажите --order-id, --version и --payment-id.')
    if args.mode == 'demo':
        demo()
        return 0
    try:
        return live(args)
    except PaymentError as exc:
        parser.exit(1, f'{exc}\n')


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding='utf-8')
    raise SystemExit(main())
