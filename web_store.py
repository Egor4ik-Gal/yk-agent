import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from secrets import token_hex

from dialogue import MOSCOW, Dialogue


VEHICLES = {'van': 'Фургон', 'truck': 'Грузовик'}
HOURS = ('08:00', '10:00', '12:00', '14:00', '16:00', '18:00', '20:00')


class OrderConflict(Exception):
    pass


class WebSessionStore:

    def __init__(self, path, clock):
        self.path = path
        self.clock = clock
        with self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS web_settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS web_orders (owner TEXT PRIMARY KEY, data TEXT NOT NULL);
            ''')
            db.execute('INSERT OR IGNORE INTO web_settings VALUES (?, ?)', ('cookie_key', token_hex(32)))
            self.cookie_key = db.execute("SELECT value FROM web_settings WHERE name='cookie_key'").fetchone()[0]

    @contextmanager
    def db(self, write=False):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        try:
            with db:
                if write:
                    db.execute('BEGIN IMMEDIATE')
                yield db
        finally:
            db.close()

    @staticmethod
    def read(db, owner):
        row = db.execute('SELECT data FROM web_orders WHERE owner=?', (owner,)).fetchone()
        if row:
            return json.loads(row['data'])
        return {'id': token_hex(16), 'revision': 0, 'quote_version': 0, 'fields': {}, 'messages': [],
                'state': 'draft', 'total': None, 'advance': None, 'paid': 0, 'vehicle': 'van',
                'checkout': None, 'payment_id': None, 'original': None, 'booked': None, 'offer': None, 'reason': None}

    @contextmanager
    def edit(self, owner):
        with self.db(write=True) as db:
            order = self.read(db, owner)
            yield db, order
            order['revision'] += 1
            db.execute('''INSERT INTO web_orders VALUES (?, ?)
                          ON CONFLICT(owner) DO UPDATE SET data=excluded.data''', (owner, json.dumps(order)))

    def get(self, owner):
        with self.db() as db:
            order = self.read(db, owner)
            if order['state'] == 'pending':
                order['hold_expired'] = order['hold_until'] <= self.clock().timestamp()
            return order

    @staticmethod
    def note(order, speaker, text):
        order['messages'].append({'speaker': speaker, 'text': text})


class WebStore(WebSessionStore):
    """SQLite fixture for the browser workflow and its demo checkout."""

    live = False

    def __init__(self, path, clock):
        super().__init__(path, clock)
        with self.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS web_slots (
                day TEXT NOT NULL, hour TEXT NOT NULL, vehicle TEXT NOT NULL,
                order_id TEXT, expires_at REAL,
                PRIMARY KEY (day, hour, vehicle)
            )''')

    def message(self, owner, text):
        with self.edit(owner) as (_, order):
            if order['state'] not in {'draft', 'quote'}:
                raise OrderConflict('Условия уже согласованы. Текущее состояние заявки показано справа.')
            self.note(order, 'customer', text)
            dialogue = Dialogue(None, clock=self.clock)
            dialogue.fields = order['fields']
            dialogue.version = order['quote_version']
            if text.casefold().strip(' .!?') in {'да', 'согласен', 'согласна', 'подтверждаю'}:
                self.note(order, 'assistant', 'Подтвердите актуальную смету кнопкой рядом с суммой.')
                return
            reply = dialogue.update(text)
            order['quote_version'] = dialogue.version
            appointment = (self.appointment(dialogue.fields['day'], dialogue.fields['hour'])
                           if dialogue.quote else None)
            if appointment and (dialogue.fields['hour'] not in HOURS or appointment <= self.clock()):
                dialogue.quote = None
                dialogue.fields.pop('hour')
                reply = 'Выберите будущий интервал на 08:00, 10:00, 12:00, 14:00, 16:00, 18:00 или 20:00.'
            order['state'] = 'quote' if dialogue.quote else 'draft'
            order['total'] = dialogue.quote.total if dialogue.quote else None
            order['advance'] = dialogue.quote.advance if dialogue.quote else None
            self.note(order, 'assistant', reply)

    @staticmethod
    def appointment(day, hour):
        return datetime.fromisoformat(f'{day}T{hour}').replace(tzinfo=MOSCOW)

    @staticmethod
    def release_expired(db, now):
        db.execute('DELETE FROM web_slots WHERE expires_at <= ?', (now.timestamp(),))

    @staticmethod
    def claim(db, day, hour, vehicle, order_id, expires_at=None):
        return bool(db.execute('INSERT OR IGNORE INTO web_slots VALUES (?, ?, ?, ?, ?)',
                               (day, hour, vehicle, order_id, expires_at)).rowcount)

    def confirm(self, owner, version):
        with self.edit(owner) as (db, order):
            if order['state'] == 'pending' and order['quote_version'] == version:
                return
            if order['state'] != 'quote' or order['quote_version'] != version:
                raise OrderConflict('Смета изменилась. Проверьте условия и подтвердите актуальную версию.')
            day, hour = (order['fields'][key] for key in ('day', 'hour'))
            now = self.clock()
            if self.appointment(day, hour) <= now:
                raise OrderConflict('Время подачи прошло. Укажите новый интервал в чате.')
            self.release_expired(db, now)
            deadline = min(now.timestamp() + 600, self.appointment(day, hour).timestamp())
            if not self.claim(db, day, hour, order['vehicle'], order['id'], deadline):
                raise OrderConflict('Интервал уже занят. Укажите другое время в чате.')
            order.update(state='pending', original={'day': day, 'hour': hour},
                         checkout=token_hex(16), hold_until=deadline)
            self.note(order, 'assistant', 'Смета согласована. Резерв действует до указанного времени, откройте страницу оплаты.')

    def offer(self, db, order, now, exclude=None):
        day, original_hour = (order['original'][key] for key in ('day', 'hour'))
        for hour in HOURS:
            if hour <= original_hour or hour == exclude or self.appointment(day, hour) <= now:
                continue
            occupied = db.execute('SELECT 1 FROM web_slots WHERE day=? AND hour=? AND vehicle=?',
                                  (day, hour, order['vehicle'])).fetchone()
            if not occupied:
                return {'id': token_hex(16), 'day': day, 'hour': hour}
        return None

    def propose(self, db, order, now, exclude=None):
        order['offer'] = self.offer(db, order, now, exclude)
        order['last_offer'] = order['offer'] or order.get('last_offer')
        if order['offer']:
            order['state'] = 'offer'
            self.note(order, 'assistant', 'Аванс уже получен. Доступен другой интервал на тех же условиях.')
        else:
            order['state'] = 'attention'
            order['reason'] += ' Подходящих интервалов нет.'
            self.note(order, 'assistant', 'Аванс получен. Диспетчер поможет согласовать новое время.')

    def pay(self, owner, checkout, late):
        with self.edit(owner) as (db, order):
            if order['checkout'] != checkout:
                raise LookupError
            if order['paid']:
                return
            now = self.clock()
            day, hour = (order['original'][key] for key in ('day', 'hour'))
            vehicle = order['vehicle']
            self.release_expired(db, now)
            if late:
                db.execute('DELETE FROM web_slots WHERE order_id=?', (order['id'],))
                self.claim(db, day, hour, vehicle, None)
            held = db.execute('UPDATE web_slots SET expires_at=NULL WHERE order_id=?', (order['id'],)).rowcount
            order.update(paid=order['advance'], payment_id=f'demo-{token_hex(8)}')
            if held or (self.appointment(day, hour) > now and self.claim(db, day, hour, vehicle, order['id'])):
                order.update(state='booked', booked=order['original'])
                self.note(order, 'assistant', 'Предоплата получена. Машина забронирована.')
                return
            order['reason'] = 'Резерв истёк, исходный интервал недоступен.'
            self.propose(db, order, now)

    def answer_offer(self, owner, offer_id, decision):
        with self.edit(owner) as (db, order):
            offer = order['offer']
            if order['state'] != 'offer' or not offer or offer['id'] != offer_id:
                raise OrderConflict('Предложение уже изменилось. Проверьте актуальный интервал.')
            order['offer'] = None
            if decision == 'decline':
                order['state'] = 'attention'
                order['reason'] += ' Клиент отказался от переноса.'
                self.note(order, 'assistant', 'Передали заявку диспетчеру. Аванс учтён.')
                return
            now = self.clock()
            day, hour = offer['day'], offer['hour']
            self.release_expired(db, now)
            if self.appointment(day, hour) > now and self.claim(db, day, hour, order['vehicle'], order['id']):
                order.update(state='booked', booked={'day': day, 'hour': hour})
                self.note(order, 'assistant', 'Перенос подтверждён. Внесённый аванс сохранён.')
                return
            self.propose(db, order, now, exclude=hour)

    def dispatch(self, day):
        with self.db() as db:
            db.execute('BEGIN')
            orders = [json.loads(row['data']) for row in db.execute('SELECT data FROM web_orders')]
            slots = db.execute('''SELECT * FROM web_slots WHERE day=? AND (expires_at IS NULL OR expires_at>?)''',
                               (day, self.clock().timestamp())).fetchall()
        by_id = {order['id']: order for order in orders}
        cells = {(slot['hour'], slot['vehicle']): {'slot': slot, 'order': by_id.get(slot['order_id'])} for slot in slots}
        scheduled = [order for order in orders if order['original'] and order['original']['day'] == day]
        return cells, scheduled, [order for order in orders if order['reason']]
