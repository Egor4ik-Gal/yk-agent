import argparse
import json
import logging
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from secrets import compare_digest
from tempfile import TemporaryDirectory

from dialogue import Dialogue, ModelParser, parse_move
from orders import MOSCOW, OrderError, Orders, Pricing
from payments import PAYMENT_ID, PaymentError, Payments
from yookassa import DemoGateway, YooKassa


EXAMPLE = ('В субботу к десяти перевезти разобранный диван и 12 коробок с Лесной на Мира. '
           'Погрузим сами, на разгрузке нужен один человек')


def webhook_app(payments, secret, orders=None):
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
            try:
                state = payments.notify(payment_id)
            finally:
                if orders:
                    orders.sync_payments(payments)
        except (PaymentError, OSError, sqlite3.Error):
            return '', 503
        return '', 200 if state in {'queued', 'verified', 'canceled'} else 503

    return app


def demo(late=False):
    with TemporaryDirectory() as folder:
        path = Path(folder) / 'demo.sqlite3'
        now = datetime.combine(datetime.now(MOSCOW).date() + timedelta(days=1), datetime.min.time(), MOSCOW)
        now += timedelta(hours=9)
        gateway = DemoGateway()
        payments = Payments(path, gateway)
        orders = Orders(path, clock=lambda: now)
        dialogue = Dialogue(payments, clock=lambda: now, orders=orders)
        example = EXAMPLE.replace('В субботу к десяти', f'{now.date()} в 10:00')
        for message in (example, 'да', 'я оплатил'):
            print(f'Клиент: {message}\nАгент: {dialogue.message(message)}')
        payment_id = next(iter(gateway.payments))
        if late:
            now += timedelta(minutes=11)
            other = Dialogue(payments, clock=lambda: now, orders=orders)
            other.message(example)
            other.message('да')
            gateway.simulate(next(pid for pid in gateway.payments if pid != payment_id))
            other.message('статус')
        gateway.simulate(payment_id)
        for _ in range(2):
            payments.notify(payment_id)
            orders.sync_payments(payments)
        print(f'Агент: {dialogue.message("статус")}')
        if late:
            print(f'Клиент: да 1\nАгент: {dialogue.message("да 1")}')
            print(f'Агент, первый интервал: {other.message("статус")}')
        count = sum(fact['order_id'] == dialogue.order_id for fact in payments.verified())
        print(f'Учтено авансов по исходной заявке: {count}')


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
    orders = Orders(args.db, read_pricing(args.profile))
    if args.mode == 'reconcile':
        result = payments.reconcile()
        orders.sync_payments(payments)
        print(json.dumps(result))
        return int('error' in result.values())
    if args.mode == 'recover':
        result = payments.recover(args.order_id, args.version, args.payment_id)
        orders.sync_payments(payments)
        print(result)
        return 0
    if args.mode == 'webhook':
        secret = os.environ.get('YOOKASSA_WEBHOOK_SECRET', '')
        if len(secret) < 24 or not all(char.isascii() and (char.isalnum() or char in '_-') for char in secret):
            raise PaymentError('Задайте YOOKASSA_WEBHOOK_SECRET длиной от 24 символов из A–Z, a–z, 0–9, _ и -.')
        webhook_app(payments, secret, orders).run(host='127.0.0.1', port=args.port)
        return 0
    key, model = os.environ.get('OPENAI_API_KEY'), os.environ.get('OPENAI_MODEL')
    if bool(key) != bool(model):
        raise PaymentError('Для модели укажите обе переменные OPENAI_API_KEY и OPENAI_MODEL.')
    dialogue = Dialogue(payments, ModelParser(model, key) if key else parse_move, orders=orders)
    print('Опишите переезд. Для выхода введите /выход.')
    try:
        while (message := input('Клиент: ').strip()) != '/выход':
            if message:
                print(f'Агент: {dialogue.message(message)}')
    except (EOFError, KeyboardInterrupt):
        print()
    return 0


def read_pricing(path):
    if path is None:
        return Pricing()
    try:
        return Pricing(**json.loads(path.read_text(encoding='utf-8-sig')))
    except (OSError, ValueError, TypeError) as exc:
        raise OrderError('Укажите корректный JSON-профиль тарифов.') from exc


def main():
    parser = argparse.ArgumentParser(description='Прототип диспетчера грузоперевозок')
    parser.add_argument('mode', choices=('demo', 'demo-late', 'chat', 'check', 'webhook', 'reconcile', 'recover',
                                         'schedule', 'exceptions'),
                        nargs='?', default='demo')
    parser.add_argument('--db', type=Path, default=Path('payments.sqlite3'))
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--order-id')
    parser.add_argument('--version', type=int)
    parser.add_argument('--payment-id')
    parser.add_argument('--profile', type=Path)
    parser.add_argument('--day', type=date.fromisoformat)
    args = parser.parse_args()
    if args.mode == 'recover' and (not args.order_id or not args.version or args.version < 1 or not args.payment_id):
        parser.error('Для recover укажите --order-id, --version и --payment-id.')
    if args.mode in {'demo', 'demo-late'}:
        demo(late=args.mode == 'demo-late')
        return 0
    try:
        if args.mode in {'schedule', 'exceptions'}:
            orders = Orders(args.db)
            day = args.day or datetime.now(MOSCOW).date()
            result = orders.schedule(day) if args.mode == 'schedule' else orders.exceptions()
            print(json.dumps(result, ensure_ascii=False))
            return 0
        return live(args)
    except (OrderError, PaymentError) as exc:
        parser.exit(1, f'{exc}\n')


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty():
            stream.reconfigure(encoding='utf-8')
    raise SystemExit(main())
