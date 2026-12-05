import re
from datetime import date, datetime
from pathlib import Path

from dialogue import MOSCOW, Dialogue, ModelError
from orders import OrderError
from payments import PaymentError, Quote
from web_store import OrderConflict, WebSessionStore


CORE_STATES = {'draft': 'quote', 'reserved': 'pending', 'expired': 'pending',
               'confirmed': 'booked', 'awaiting_transfer': 'offer', 'needs_dispatch': 'attention'}
VEHICLE_KEYS = {'van-1': 'van', 'truck-1': 'truck'}
REASONS = {None: 'Исходный интервал недоступен после поздней оплаты.',
           'transfer_declined': 'Клиент отказался от предложенного переноса.',
           'no_alternative': 'Подходящих интервалов после поздней оплаты не найдено.',
           'payment_mismatch': 'Сумма, валюта или другие реквизиты платежа расходятся со сметой.'}
PAYMENT_MESSAGES = {'pending': 'Ожидаем подтверждения оплаты.', 'waiting_for_capture': 'Ожидаем подтверждения оплаты.',
                    'uncertain': 'Попытка создания платежа на сверке.', 'canceled': 'Платёж отменён.',
                    'unavailable': 'Ссылка на оплату ещё не создана.'}


def interval(value):
    return {'day': value[:10], 'hour': value[11:16]} if value else None


def order_view(snapshot):
    return {
        'id': snapshot['id'], 'fields': snapshot['fields'], 'quote_version': snapshot['version'],
        'state': CORE_STATES[snapshot['state']], 'total': snapshot['total'], 'advance': snapshot['advance'],
        'paid': snapshot['paid'], 'payment_id': snapshot['payment_id'],
        'original': interval(snapshot['requested_start']), 'booked': interval(snapshot['booked_start']),
    }


class LiveWebStore(WebSessionStore):
    live = True

    def __init__(self, path, orders, payments, parser, clock):
        if Path(path).resolve() in {Path(orders.path).resolve(), Path(payments.path).resolve()}:
            raise ValueError('Для переписки и заказов нужны отдельные файлы SQLite.')
        super().__init__(path, clock)
        self.orders = orders
        self.payments = payments
        self.parser = parser

    def read_session(self, owner):
        with self.db() as db:
            return self.read(db, owner)

    def get(self, owner):
        web = self.read_session(owner)
        order_id = web.get('core_id')
        if not order_id:
            return web
        snapshot = self.orders.get(owner, order_id)
        if snapshot['state'] == 'draft' and web['quote_version'] != snapshot['version']:
            return web
        payment_state, link = self.payments.checkout_details(order_id, snapshot['version'])
        if payment_state == 'verified' and not snapshot['paid']:
            self.orders.sync_payments(self.payments)
            snapshot = self.orders.get(owner, order_id)
        view = order_view(snapshot)
        if payment_state == 'canceled' and not view['paid']:
            view['state'] = 'canceled'
        offer = interval(snapshot['proposed_start'])
        if offer:
            offer['id'] = snapshot['proposal_version']
        view.update(offer=offer, hold_expired=snapshot['state'] == 'expired', checkout_url=link,
                    payment_issue=payment_state == 'mismatch',
                    hold_until=datetime.fromisoformat(snapshot['reserved_until']).timestamp()
                    if snapshot['reserved_until'] else None)
        view['revision'] = ':'.join(str(value) for value in (web['revision'], view['state'],
                                      snapshot['version'], snapshot['proposal_version'], payment_state,
                                      bool(link), view['hold_expired']))
        return web | view

    def message(self, owner, text):
        if text.lower().strip(' .!?') in {'да', 'согласен', 'согласна', 'подтверждаю'}:
            with self.edit(owner) as (_, web):
                self.note(web, 'assistant', 'Подтвердите актуальную смету кнопкой рядом с суммой.')
            return
        current = self.read_session(owner)
        if current.get('core_id') and self.orders.get(owner, current['core_id'])['state'] != 'draft':
            raise OrderConflict('Смета уже согласована. Проверьте состояние заявки.')
        failure = None
        try:
            fields = self.parser(text, self.clock().astimezone(MOSCOW).date())
        except ModelError as exc:
            failure = exc
            fields = {}
        with self.edit(owner) as (_, web):
            if current['revision'] != web['revision']:
                raise OrderConflict('Заявка изменилась. Проверьте переписку и повторите сообщение.')
            dialogue = Dialogue(self.payments, lambda *_: fields, self.clock, orders=self.orders,
                                owner_id=owner, order_id=web.get('core_id'))
            if dialogue.accepted:
                raise OrderConflict('Смета уже согласована. Проверьте состояние заявки.')
            dialogue.fields = web['fields']
            dialogue.quote = None
            reply = (f'{failure} Повторите сообщение, чтобы получить актуальную смету.'
                     if failure else dialogue.message(text))
            quote = dialogue.quote
            web.update(core_id=dialogue.order_id, fields=dialogue.fields, quote_version=quote.version if quote else 0,
                       state='quote' if quote else 'draft', total=quote.total if quote else None,
                       advance=quote.advance if quote else None)
            self.note(web, 'customer', text)
            self.note(web, 'assistant', reply)

    def confirm(self, owner, version):
        with self.edit(owner) as (_, web):
            if not web.get('core_id') or not version or web['quote_version'] != version:
                raise OrderConflict('Подтвердите актуальную смету.')
            try:
                quote = self.orders.reserve(owner, web['core_id'], version)
            except OrderError as exc:
                raise OrderConflict(str(exc)) from exc
        try:
            self.payments.create(quote)
        except PaymentError as exc:
            raise OrderConflict(str(exc)) from exc
        finally:
            self.orders.sync_payments(self.payments)

    def refresh_payment(self, owner):
        web = self.read_session(owner)
        if not web.get('core_id'):
            raise OrderConflict('Сначала оформите заявку.')
        snapshot = self.orders.get(owner, web['core_id'])
        if snapshot['state'] not in {'reserved', 'expired'}:
            return
        quote = Quote(snapshot['id'], snapshot['version'], snapshot['total'], snapshot['advance'])
        try:
            status = self.payments.status(quote)
        except PaymentError as exc:
            raise OrderConflict(str(exc)) from exc
        finally:
            self.orders.sync_payments(self.payments)
        if status in PAYMENT_MESSAGES:
            with self.edit(owner) as (_, web):
                self.note(web, 'assistant', PAYMENT_MESSAGES[status])

    def answer_offer(self, owner, offer_id, decision):
        web = self.read_session(owner)
        if not web.get('core_id') or not re.fullmatch(r'[1-9][0-9]{0,8}', offer_id or ''):
            raise OrderConflict('Предложение уже изменилось. Проверьте актуальный интервал.')
        version = int(offer_id)
        snapshot = self.orders.get(owner, web['core_id'])
        if snapshot['state'] != 'awaiting_transfer' or snapshot['proposal_version'] != version:
            raise OrderConflict('Предложение уже изменилось. Проверьте актуальный интервал.')
        self.orders.respond_to_transfer(owner, web['core_id'], version, accept=decision == 'accept')

    def dispatch(self, day):
        self.orders.sync_payments(self.payments)
        slots, scheduled, exceptions = self.orders.dispatch_snapshot(date.fromisoformat(day))
        orders = [order_view(snapshot) for snapshot in scheduled]
        by_id = {order['id']: order for order in orders}
        cells = {(slot['start'][11:16], VEHICLE_KEYS[slot['vehicle']]):
                 {'slot': {'expires_at': slot['reserved_until']}, 'order': by_id.get(slot['order_id'])}
                 for slot in slots if slot['order_id']}
        issues = [order_view(snapshot) | {
            'reason': REASONS.get(snapshot['reason'], snapshot['reason']),
            'last_offer': interval(snapshot['last_proposal']),
            'payment_id': snapshot['exception_payment_id'] or snapshot['payment_id'],
        } for snapshot in exceptions]
        return cells, orders, issues
