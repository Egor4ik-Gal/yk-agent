import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from uuid import uuid4

from payments import Quote


MOSCOW = timezone(timedelta(hours=3))
HOURS = range(8, 21, 2)
HORIZON_DAYS = 14
VEHICLES = {'van-1': (300, 170, 170), 'truck-1': (420, 200, 200)}


class OrderError(Exception):
    pass


@dataclass(frozen=True)
class Pricing:
    van: int = 320_000
    truck: int = 480_000
    loader: int = 80_000
    suburb: int = 120_000
    advance_percent: int = 25

    def __post_init__(self):
        rates = (self.van, self.truck, self.loader, self.suburb)
        if any(type(rate) is not int or not 0 <= rate <= 100_000_000 for rate in rates):
            raise OrderError('Тарифы должны быть указаны в целых копейках.')
        if min(self.van, self.truck) < 100:
            raise OrderError('Базовый тариф должен быть не меньше одного рубля.')
        if type(self.advance_percent) is not int or not 1 <= self.advance_percent <= 100:
            raise OrderError('Доля аванса должна быть целым процентом от 1 до 100.')

    def calculate(self, fields, vehicle):
        workers = [fields.get('loaders'), fields.get('unloaders')]
        if any(type(count) is not int or not 0 <= count <= 20 for count in workers):
            raise OrderError('Укажите число грузчиков от 0 до 20 на каждом адресе.')
        inferred_zone = 'suburb' if any(fields[name].strip().lower().startswith('пригород:')
                                        for name in ('pickup', 'dropoff')) else 'city'
        zone = fields.get('zone', inferred_zone)
        if zone not in ('city', 'suburb'):
            raise OrderError('Доступные зоны перевозки — город и пригород.')
        if inferred_zone == 'suburb' and zone == 'city':
            raise OrderError('Адрес в пригороде требует пригородного тарифа.')
        base = self.van if vehicle == 'van-1' else self.truck
        total = base + self.loader * sum(workers) + (self.suburb if zone == 'suburb' else 0)
        return total, total * self.advance_percent // 100


def vehicle_for(fields):
    dimensions = fields.get('dimensions_cm')
    if dimensions is None:
        return 'van-1'
    if (not isinstance(dimensions, (list, tuple)) or len(dimensions) != 3
            or any(type(size) is not int or size <= 0 for size in dimensions)):
        raise OrderError('Укажите три положительных габарита груза в сантиметрах.')
    for vehicle, capacity in VEHICLES.items():
        if all(size <= limit for size, limit in zip(sorted(dimensions), sorted(capacity))):
            return vehicle
    raise OrderError('Груз превышает габариты доступных машин.')


def slot_start(day, hour):
    return int(datetime.combine(day, time(hour), MOSCOW).timestamp())


def local_time(timestamp):
    return datetime.fromtimestamp(timestamp, MOSCOW).isoformat(timespec='minutes')


class Orders:
    def __init__(self, path, pricing=Pricing(), clock=lambda: datetime.now(MOSCOW)):
        self.path = path
        self.pricing = pricing
        self.clock = clock
        with self.db() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS orders (
                    id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, version INTEGER NOT NULL,
                    state TEXT NOT NULL, booked_start INTEGER, payment_id TEXT UNIQUE,
                    paid INTEGER NOT NULL DEFAULT 0, proposed_start INTEGER,
                    proposal_version INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS order_quotes (
                    order_id TEXT NOT NULL REFERENCES orders(id), version INTEGER NOT NULL,
                    fields TEXT NOT NULL, requested_start INTEGER NOT NULL, vehicle TEXT NOT NULL,
                    total INTEGER NOT NULL, advance INTEGER NOT NULL,
                    PRIMARY KEY (order_id, version)
                );
                CREATE TABLE IF NOT EXISTS slot_allocations (
                    vehicle TEXT NOT NULL, starts_at INTEGER NOT NULL,
                    order_id TEXT NOT NULL UNIQUE REFERENCES orders(id), reserved_until INTEGER,
                    PRIMARY KEY (vehicle, starts_at)
                );
                CREATE TABLE IF NOT EXISTS order_events (
                    id INTEGER PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
                    created_at INTEGER NOT NULL, event TEXT NOT NULL,
                    starts_at INTEGER, proposal_version INTEGER
                );
                CREATE TABLE IF NOT EXISTS dispatch_exceptions (
                    id INTEGER PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
                    payment_id TEXT NOT NULL, advance INTEGER NOT NULL,
                    reason TEXT NOT NULL, created_at INTEGER NOT NULL,
                    UNIQUE (order_id, payment_id, reason)
                );
            ''')

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, isolation_level='IMMEDIATE', timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA foreign_keys=ON')
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            now = int(self.clock().timestamp())
            self.expire(db, now)
            yield db, now

    @staticmethod
    def event(db, order_id, now, event, starts_at=None, proposal_version=None):
        db.execute('''INSERT INTO order_events (order_id, created_at, event, starts_at, proposal_version)
                      VALUES (?, ?, ?, ?, ?)''', (order_id, now, event, starts_at, proposal_version))

    def expire(self, db, now):
        expired = db.execute('SELECT order_id, starts_at FROM slot_allocations WHERE reserved_until<=?', (now,))
        for row in expired.fetchall():
            order_id = row['order_id']
            db.execute('DELETE FROM slot_allocations WHERE order_id=?', (order_id,))
            db.execute("UPDATE orders SET state='expired' WHERE id=? AND state='reserved'", (order_id,))
            self.event(db, order_id, now, 'reserve_expired', row['starts_at'])

    @staticmethod
    def order(db, order_id, owner_id=None):
        return db.execute('''SELECT o.*, q.fields, q.requested_start, q.vehicle, q.total, q.advance,
                                    a.reserved_until
                             FROM orders o JOIN order_quotes q ON q.order_id=o.id AND q.version=o.version
                             LEFT JOIN slot_allocations a ON a.order_id=o.id
                             WHERE o.id=? AND (? IS NULL OR o.owner_id=?)''',
                          (order_id, owner_id, owner_id)).fetchone()

    def owned(self, db, owner_id, order_id):
        row = self.order(db, order_id, owner_id) if isinstance(owner_id, str) and owner_id else None
        if row is None:
            raise OrderError('Заявка не найдена.')
        return row

    @staticmethod
    def free(db, vehicle, start):
        return db.execute('SELECT 1 FROM slot_allocations WHERE vehicle=? AND starts_at=?',
                          (vehicle, start)).fetchone() is None

    def estimate(self, owner_id, fields, order_id=None):
        if not isinstance(owner_id, str) or not owner_id:
            raise OrderError('Для заявки требуется клиентская сессия.')
        for name in ('pickup', 'dropoff', 'cargo'):
            value = fields.get(name)
            if not isinstance(value, str) or not value.strip() or len(value) > 300:
                raise OrderError('Проверьте адреса и описание груза.')
        try:
            requested = datetime.fromisoformat(f"{fields['day']}T{fields['hour']}")
        except (KeyError, ValueError) as exc:
            raise OrderError('Укажите дату и время по Москве.') from exc
        if (requested.hour not in HOURS or requested.minute or requested.second or requested.microsecond
                or requested.tzinfo is not None):
            raise OrderError('Доступны двухчасовые интервалы с началом в 08:00, 10:00, …, 20:00 МСК.')
        start = slot_start(requested.date(), requested.hour)
        vehicle = vehicle_for(fields)
        total, advance = self.pricing.calculate(fields, vehicle)
        with self.transaction() as (db, now):
            today = datetime.fromtimestamp(now, MOSCOW).date()
            if start <= now or requested.date() >= today + timedelta(days=HORIZON_DAYS):
                raise OrderError('Выберите будущий интервал в пределах ближайших 14 календарных дней.')
            if order_id is None:
                order_id, version = uuid4().hex, 1
                db.execute("INSERT INTO orders (id, owner_id, version, state) VALUES (?, ?, ?, 'draft')",
                           (order_id, owner_id, version))
            else:
                previous = self.owned(db, owner_id, order_id)
                if previous['state'] != 'draft':
                    raise OrderError('Смета уже согласована.')
                version = previous['version'] + 1
                db.execute('UPDATE orders SET version=? WHERE id=?', (version, order_id))
            if not self.free(db, vehicle, start):
                raise OrderError('На это время машина занята. Выберите другой интервал.')
            details = {name: fields[name] for name in ('pickup', 'dropoff', 'cargo', 'day', 'hour',
                                                      'loaders', 'unloaders', 'zone', 'dimensions_cm') if name in fields}
            db.execute('''INSERT INTO order_quotes (order_id, version, fields, requested_start, vehicle, total, advance)
                          VALUES (?, ?, ?, ?, ?, ?, ?)''',
                       (order_id, version, json.dumps(details, ensure_ascii=False), start, vehicle, total, advance))
            self.event(db, order_id, now, 'quoted', start)
        return Quote(order_id, version, total, advance)

    def reserve(self, owner_id, order_id, version):
        with self.transaction() as (db, now):
            row = self.owned(db, owner_id, order_id)
            if row['version'] != version:
                raise OrderError('Подтвердите актуальную версию сметы.')
            if row['state'] == 'reserved':
                return Quote(order_id, version, row['total'], row['advance'])
            if row['state'] != 'draft':
                raise OrderError('Резерв уже обработан. Проверьте статус заявки.')
            start = row['requested_start']
            if start <= now or not self.free(db, row['vehicle'], start):
                raise OrderError('Машина больше недоступна на это время. Выберите другой интервал.')
            db.execute('INSERT INTO slot_allocations VALUES (?, ?, ?, ?)',
                       (row['vehicle'], start, order_id, min(start, now + 600)))
            db.execute("UPDATE orders SET state='reserved' WHERE id=?", (order_id,))
            self.event(db, order_id, now, 'reserved', start)
            return Quote(order_id, version, row['total'], row['advance'])

    def sync_payments(self, payments):
        issues = payments.issues()
        facts = payments.verified()
        with self.transaction() as (db, now):
            for issue in issues:
                row = self.order(db, issue['order_id'])
                if row is not None and row['payment_id'] != issue['payment_id']:
                    self.add_exception(db, now, row['id'], issue['payment_id'], issue['advance'], 'payment_mismatch')
            for fact in facts:
                self.apply_payment(db, now, fact)

    def apply_payment(self, db, now, fact):
        row = self.order(db, fact['order_id'])
        payment_id = fact['payment_id']
        if row is None or row['payment_id'] == payment_id:
            return
        linked = db.execute('SELECT 1 FROM orders WHERE payment_id=?', (payment_id,)).fetchone()
        if (linked or row['version'] != fact['version'] or row['advance'] != fact['advance']
                or row['state'] not in {'reserved', 'expired'}):
            self.add_exception(db, now, row['id'], payment_id, fact['advance'], 'payment_mismatch')
            return
        db.execute('UPDATE orders SET payment_id=?, paid=? WHERE id=?', (payment_id, fact['advance'], row['id']))
        db.execute("DELETE FROM dispatch_exceptions WHERE order_id=? AND payment_id=? AND reason='payment_mismatch'",
                   (row['id'], payment_id))
        self.event(db, row['id'], now, 'advance_received')
        start = row['requested_start']
        if start > now and (row['state'] == 'reserved' or self.free(db, row['vehicle'], start)):
            self.book(db, now, row, start)
            return
        self.propose(db, now, row, start)

    def book(self, db, now, row, start):
        db.execute('DELETE FROM slot_allocations WHERE order_id=?', (row['id'],))
        db.execute('INSERT INTO slot_allocations VALUES (?, ?, ?, NULL)', (row['vehicle'], start, row['id']))
        db.execute("UPDATE orders SET state='confirmed', booked_start=?, proposed_start=NULL WHERE id=?",
                   (start, row['id']))
        self.event(db, row['id'], now, 'booked', start)

    def propose(self, db, now, row, after):
        today = datetime.fromtimestamp(now, MOSCOW).date()
        for offset in range(HORIZON_DAYS):
            for hour in HOURS:
                start = slot_start(today + timedelta(days=offset), hour)
                if start > max(after, now) and self.free(db, row['vehicle'], start):
                    version = row['proposal_version'] + 1
                    db.execute('''UPDATE orders SET state='awaiting_transfer', proposed_start=?, proposal_version=?
                                  WHERE id=?''', (start, version, row['id']))
                    self.event(db, row['id'], now, 'transfer_proposed', start, version)
                    return
        self.escalate(db, now, row['id'], 'no_alternative')

    @staticmethod
    def add_exception(db, now, order_id, payment_id, advance, reason):
        db.execute('''INSERT INTO dispatch_exceptions (order_id, payment_id, advance, reason, created_at)
                      VALUES (?, ?, ?, ?, ?) ON CONFLICT (order_id, payment_id, reason) DO NOTHING''',
                   (order_id, payment_id, advance, reason, now))

    def escalate(self, db, now, order_id, reason):
        db.execute("UPDATE orders SET state='needs_dispatch', proposed_start=NULL WHERE id=?", (order_id,))
        row = self.order(db, order_id)
        self.add_exception(db, now, order_id, row['payment_id'], row['paid'], reason)
        self.event(db, order_id, now, reason)

    def respond_to_transfer(self, owner_id, order_id, proposal_version, *, accept):
        if type(accept) is not bool or type(proposal_version) is not int or proposal_version <= 0:
            raise OrderError('Укажите согласие или отказ от предложенного времени.')
        with self.transaction() as (db, now):
            row = self.owned(db, owner_id, order_id)
            if row['state'] == 'awaiting_transfer' and row['proposal_version'] == proposal_version:
                start = row['proposed_start']
                if not accept:
                    self.escalate(db, now, order_id, 'transfer_declined')
                elif start > now and self.free(db, row['vehicle'], start):
                    self.book(db, now, row, start)
                else:
                    self.propose(db, now, row, start)
                row = self.owned(db, owner_id, order_id)
            return self.snapshot(row)

    @staticmethod
    def snapshot(row):
        details = {key: row[key] for key in ('id', 'version', 'state', 'vehicle', 'total', 'advance',
                                             'paid', 'payment_id', 'proposal_version')}
        details['fields'] = json.loads(row['fields'])
        details['balance'] = row['total'] - row['paid']
        active = row['booked_start']
        if row['state'] == 'reserved':
            active = row['requested_start']
        details['slot_id'] = f'{row["vehicle"]}:{active}' if active is not None else None
        details['proposed_slot_id'] = (f'{row["vehicle"]}:{row["proposed_start"]}'
                                       if row['proposed_start'] is not None else None)
        for key in ('requested_start', 'booked_start', 'proposed_start', 'reserved_until'):
            details[key] = local_time(row[key]) if row[key] is not None else None
        return details

    def get(self, owner_id, order_id):
        with self.transaction() as (db, _):
            return self.snapshot(self.owned(db, owner_id, order_id))

    def history(self, owner_id, order_id):
        with self.transaction() as (db, _):
            self.owned(db, owner_id, order_id)
            rows = db.execute('''SELECT event, created_at, starts_at, proposal_version FROM order_events
                                 WHERE order_id=? ORDER BY id''', (order_id,))
            return [dict(row) for row in rows]

    def schedule(self, day):
        with self.transaction() as (db, now):
            return self.schedule_at(db, now, day)

    @staticmethod
    def schedule_at(db, now, day):
        rows = db.execute('SELECT * FROM slot_allocations WHERE starts_at BETWEEN ? AND ?',
                          (slot_start(day, 8), slot_start(day, 20)))
        taken = {(row['vehicle'], row['starts_at']): row for row in rows}
        slots = []
        for hour in HOURS:
            starts_at = slot_start(day, hour)
            for vehicle in VEHICLES:
                allocation = taken.get((vehicle, starts_at))
                state = 'past' if starts_at <= now else 'free'
                if allocation:
                    state = 'reserved' if allocation['reserved_until'] is not None else 'confirmed'
                slots.append({'id': f'{vehicle}:{starts_at}', 'vehicle': vehicle, 'start': local_time(starts_at),
                              'end': local_time(starts_at + 7200), 'state': state,
                              'order_id': allocation['order_id'] if allocation else None,
                              'reserved_until': local_time(allocation['reserved_until']) if state == 'reserved' else None})
        return slots

    def dispatch_snapshot(self, day):
        with self.transaction() as (db, now):
            slots = self.schedule_at(db, now, day)
            start, end = slot_start(day, 8), slot_start(day, 20)
            ids = db.execute('''SELECT o.id FROM orders o JOIN order_quotes q
                                ON q.order_id=o.id AND q.version=o.version WHERE o.state<>'draft'
                                AND (q.requested_start BETWEEN ? AND ? OR o.booked_start BETWEEN ? AND ?)''',
                             (start, end, start, end))
            scheduled = [self.snapshot(self.order(db, row['id'])) for row in ids]
            issues = db.execute('''SELECT o.id,
                                    (SELECT e.starts_at FROM order_events e WHERE e.order_id=o.id
                                     AND e.event='transfer_proposed' ORDER BY e.id DESC LIMIT 1) AS offer,
                                    (SELECT e.reason FROM dispatch_exceptions e WHERE e.order_id=o.id
                                     ORDER BY e.id DESC LIMIT 1) AS reason,
                                    (SELECT e.payment_id FROM dispatch_exceptions e WHERE e.order_id=o.id
                                     ORDER BY e.id DESC LIMIT 1) AS exception_payment_id
                                  FROM orders o WHERE EXISTS (SELECT 1 FROM order_events e
                                      WHERE e.order_id=o.id AND e.event='transfer_proposed')
                                  OR EXISTS (SELECT 1 FROM dispatch_exceptions e WHERE e.order_id=o.id)''')
            exceptions = []
            for row in issues:
                details = self.snapshot(self.order(db, row['id']))
                details.update(reason=row['reason'], exception_payment_id=row['exception_payment_id'],
                               last_proposal=local_time(row['offer']) if row['offer'] is not None else None)
                exceptions.append(details)
            return slots, scheduled, exceptions

    def exceptions(self):
        with self.db() as db:
            rows = db.execute('''SELECT e.*, q.requested_start, q.vehicle, o.booked_start FROM dispatch_exceptions e
                                 JOIN orders o ON o.id=e.order_id
                                 JOIN order_quotes q ON q.order_id=o.id AND q.version=o.version ORDER BY e.id''')
            return [dict(row) for row in rows]
