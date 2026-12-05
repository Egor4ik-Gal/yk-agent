import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit


PAYMENT_STATUSES = {'pending', 'waiting_for_capture', 'succeeded', 'canceled'}
PAYMENT_ID = re.compile(r'[A-Za-z0-9_-]{1,128}')


class PaymentError(Exception):
    pass


class PaymentMismatch(PaymentError):
    pass


@dataclass(frozen=True)
class Quote:
    order_id: str
    version: int
    total: int
    advance: int


@dataclass(frozen=True)
class Payment:
    id: str
    status: str
    amount: int
    currency: str
    url: str | None = None
    test: bool = False
    description: str | None = None


def payment_description(order_id, version):
    return f'Аванс за перевозку {order_id} / {version}'


def checkout_url(url):
    try:
        parts = urlsplit(url or '')
        if parts.scheme == 'https' and parts.hostname and parts.username is None and parts.password is None:
            return url
    except ValueError:
        pass
    return None


def money(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9]{1,12}\.[0-9]{2}', value):
        raise PaymentError('Некорректная сумма платежа.')
    return int(value.replace('.', ''))


def payment_from_json(data):
    try:
        confirmation = data.get('confirmation') or {}
        payment = Payment(data['id'], data['status'], money(data['amount']['value']),
                          data['amount']['currency'], data.get('confirmation_url', confirmation.get('confirmation_url')),
                          data.get('test') is True, data.get('description'))
        if not all(isinstance(value, str) and value for value in (payment.id, payment.status, payment.currency)):
            raise TypeError
        if payment.url is not None and not isinstance(payment.url, str):
            raise TypeError
        return payment
    except (AttributeError, KeyError, TypeError) as exc:
        raise PaymentError('Некорректный ответ ЮKassa.') from exc


class Payments:
    def __init__(self, path, gateway):
        self.path = path
        self.gateway = gateway
        with self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS payments (
                    order_id TEXT NOT NULL, version INTEGER NOT NULL, advance INTEGER NOT NULL,
                    payment_id TEXT UNIQUE, url TEXT, state TEXT NOT NULL, link_checked INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (order_id, version)
                );
                CREATE TABLE IF NOT EXISTS notifications (payment_id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS payment_issues (payment_id TEXT PRIMARY KEY, observed_amount INTEGER NOT NULL);
            ''')

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, quote):
        if type(quote.advance) is not int or not 0 < quote.advance <= quote.total:
            raise PaymentError('Некорректный аванс в смете.')
        key = (quote.order_id, quote.version)
        with self.db() as db:
            inserted = db.execute('''INSERT OR IGNORE INTO payments (order_id, version, advance, state)
                                     VALUES (?, ?, ?, ?)''',
                                  (*key, quote.advance, 'creating')).rowcount
            if not inserted:
                row = db.execute('SELECT * FROM payments WHERE order_id=? AND version=?', key).fetchone()
        if not inserted:
            if row['advance'] == quote.advance and row['url']:
                return self.checkout_link(row['payment_id'], row['url'], row['advance'], row['link_checked'])
            raise PaymentError('Попытка уже записана. Нужна сверка с магазином.')

        try:
            payment = self.gateway.create(quote)
            url = checkout_url(payment.url)
            if (not isinstance(payment.id, str) or not PAYMENT_ID.fullmatch(payment.id)
                    or payment.status != 'pending' or not url):
                raise PaymentError('ЮKassa не вернула ссылку для оплаты.')
            if payment.amount != quote.advance or payment.currency != 'RUB':
                raise PaymentError('Сумма или валюта ответа не совпадает со сметой.')
            with self.db() as db:
                attached = db.execute('''UPDATE payments SET payment_id=?, url=?, state='pending'
                                         WHERE order_id=? AND version=? AND state='creating' ''',
                                      (payment.id, url, *key)).rowcount
                if not attached:
                    raise PaymentError('Попытка уже обработана. Запросите статус платежа.')
        except (PaymentError, OSError, ValueError, sqlite3.IntegrityError) as exc:
            with self.db() as db:
                db.execute("UPDATE payments SET state='uncertain' WHERE order_id=? AND version=? AND state='creating'",
                           key)
            raise PaymentError('Не удалось сохранить ссылку. Проверьте попытку в магазине.') from exc
        return self.checkout_link(payment.id, url, quote.advance, False)

    def recover(self, order_id, version, payment_id):
        if not isinstance(payment_id, str) or not PAYMENT_ID.fullmatch(payment_id):
            raise PaymentError('Некорректный идентификатор платежа.')
        key = (order_id, version)
        with self.db() as db:
            row = db.execute('SELECT advance, payment_id FROM payments WHERE order_id=? AND version=?', key).fetchone()
        if row is None:
            raise PaymentError('Попытка для этой версии сметы не найдена.')
        if row['payment_id'] == payment_id:
            return self.notify(payment_id)
        if row['payment_id'] is not None:
            raise PaymentError('У этой версии сметы уже есть другой платёж.')

        actual = self.gateway.verify(payment_id)
        self.validate_rest(actual, payment_id, row['advance'])
        if actual.description != payment_description(*key):
            raise PaymentError('Описание платежа в ЮKassa не совпадает с заявкой и версией сметы.')
        try:
            with self.db() as db:
                db.execute('''UPDATE payments SET payment_id=?, url=?, state='pending', link_checked=1
                              WHERE order_id=? AND version=? AND state IN ('creating', 'uncertain')
                              AND payment_id IS NULL''', (payment_id, checkout_url(actual.url), *key))
                saved = db.execute('SELECT payment_id FROM payments WHERE order_id=? AND version=?', key).fetchone()
        except sqlite3.IntegrityError as exc:
            raise PaymentError('Платёж уже привязан к другой смете.') from exc
        if saved['payment_id'] != payment_id:
            raise PaymentError('К смете уже привязали другой платёж.')
        return self.record_verified_state(actual, payment_id, row['advance'])

    def checkout_link(self, payment_id, url, advance, checked):
        if not checked:
            self.verify_checkout(payment_id, advance)
        with self.db() as db:
            queued = db.execute('SELECT 1 FROM notifications WHERE payment_id=?', (payment_id,)).fetchone()
        if queued:
            self.notify(payment_id)
        with self.db() as db:
            state = db.execute('SELECT state FROM payments WHERE payment_id=?', (payment_id,)).fetchone()['state']
            issue = db.execute('SELECT 1 FROM payment_issues WHERE payment_id=?', (payment_id,)).fetchone()
        if state == 'canceled':
            raise PaymentError('Платёж отменён в ЮKassa.')
        if state == 'verified':
            raise PaymentError('Предоплата уже подтверждена сверкой.')
        if issue:
            raise PaymentMismatch('Платёж передан диспетчеру на сверку.')
        return url

    def verify_checkout(self, payment_id, advance):
        actual = self.gateway.verify(payment_id)
        state = self.record_verified_state(actual, payment_id, advance)
        with self.db() as db:
            db.execute('UPDATE payments SET link_checked=1 WHERE payment_id=?', (payment_id,))
        return state

    def status(self, quote):
        with self.db() as db:
            row = db.execute('SELECT payment_id, state, advance, link_checked FROM payments WHERE order_id=? AND version=?',
                             (quote.order_id, quote.version)).fetchone()
        if row is None:
            return 'unavailable'
        if not row['payment_id']:
            return 'uncertain'
        if row['state'] in {'verified', 'canceled'}:
            return row['state']
        if not row['link_checked']:
            return self.verify_checkout(row['payment_id'], row['advance'])
        observed = self.gateway.read(row['payment_id'])
        if (observed.id, observed.amount, observed.currency) != (row['payment_id'], row['advance'], 'RUB'):
            raise PaymentError('Данные платежа в MCP не совпадают со сметой.')
        if observed.status in {'succeeded', 'canceled'}:
            return self.notify(row['payment_id'])
        if observed.status not in PAYMENT_STATUSES:
            raise PaymentError('MCP вернул неизвестный статус платежа.')
        return observed.status

    def checkout_details(self, order_id, version):
        with self.db() as db:
            row = db.execute('''SELECT p.url, p.state, p.link_checked,
                                EXISTS (SELECT 1 FROM payment_issues i WHERE i.payment_id=p.payment_id) AS issue
                                FROM payments p WHERE p.order_id=? AND p.version=?''',
                             (order_id, version)).fetchone()
        if row is None:
            return None, None
        if row['state'] == 'pending' and row['issue']:
            return 'mismatch', None
        url = checkout_url(row['url']) if row['state'] == 'pending' and row['link_checked'] else None
        return row['state'], url

    def notify(self, payment_id):
        if not isinstance(payment_id, str) or not PAYMENT_ID.fullmatch(payment_id):
            raise PaymentError('Некорректный идентификатор платежа.')
        with self.db() as db:
            db.execute('''INSERT OR IGNORE INTO notifications
                          SELECT ? WHERE NOT EXISTS (
                              SELECT 1 FROM payments WHERE payment_id=? AND state IN ('verified', 'canceled')
                          )''', (payment_id, payment_id))
            row = db.execute('SELECT advance, state FROM payments WHERE payment_id=?', (payment_id,)).fetchone()
        if row is None:
            return 'queued'
        if row['state'] in {'verified', 'canceled'}:
            return row['state']
        actual = self.gateway.verify(payment_id)
        return self.record_verified_state(actual, payment_id, row['advance'])

    @staticmethod
    def validate_rest(actual, payment_id, advance):
        if (actual.id, actual.amount, actual.currency, actual.test) != (payment_id, advance, 'RUB', True):
            raise PaymentMismatch('REST-сверка не подтвердила реквизиты тестового платежа.')
        if actual.status not in PAYMENT_STATUSES:
            raise PaymentError('REST API вернул неизвестный статус платежа.')

    def record_verified_state(self, actual, payment_id, advance):
        try:
            self.validate_rest(actual, payment_id, advance)
        except PaymentMismatch:
            amount = actual.amount if actual.id == payment_id else advance
            with self.db() as db:
                db.execute('INSERT OR IGNORE INTO payment_issues VALUES (?, ?)', (payment_id, amount))
            raise
        with self.db() as db:
            if actual.status in {'succeeded', 'canceled'}:
                state = 'verified' if actual.status == 'succeeded' else 'canceled'
                db.execute("UPDATE payments SET state=? WHERE payment_id=? AND state='pending'",
                           (state, payment_id))
                db.execute('DELETE FROM notifications WHERE payment_id=?', (payment_id,))
            saved = db.execute('SELECT state FROM payments WHERE payment_id=?', (payment_id,)).fetchone()['state']
        return actual.status if saved == 'pending' else saved

    def reconcile(self):
        with self.db() as db:
            ids = [row['payment_id'] for row in db.execute("SELECT payment_id FROM payments WHERE state='pending'")]
        results = {}
        for payment_id in ids:
            try:
                results[payment_id] = self.notify(payment_id)
            except (PaymentError, OSError):
                results[payment_id] = 'error'
        return results

    def verified(self):
        with self.db() as db:
            return [dict(row) for row in db.execute('''
                SELECT order_id, version, payment_id, advance FROM payments WHERE state='verified'
            ''')]

    def issues(self):
        with self.db() as db:
            return [dict(row) for row in db.execute('''
                SELECT p.order_id, p.version, p.payment_id, i.observed_amount AS advance
                FROM payment_issues i JOIN payments p ON p.payment_id=i.payment_id WHERE p.state='pending'
            ''')]
