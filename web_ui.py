import argparse
import os
from datetime import date, datetime, timedelta
from hmac import digest
from pathlib import Path
from secrets import compare_digest, token_hex, token_urlsafe

from flask import Flask, abort, jsonify, redirect, render_template, request, session, url_for

from dialogue import MOSCOW
from web_store import HOURS, VEHICLES, OrderConflict, WebStore


STATES = {'draft': 'Сбор деталей', 'quote': 'Смета готова', 'pending': 'Ожидаем предоплату',
          'booked': 'Бронь подтверждена', 'offer': 'Предложен перенос', 'attention': 'У диспетчера',
          'canceled': 'Платёж отменён'}
MONTHS = ('января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
          'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря')
EXAMPLE = ('В субботу к десяти перевезти разобранный диван и 12 коробок с Лесной на Мира. '
           'Погрузим сами, на разгрузке нужен один человек')


def rubles(kopecks):
    whole, fraction = divmod(kopecks, 100)
    amount = f'{whole:,}'.replace(',', ' ')
    return f'{amount},{fraction:02} ₽' if fraction else f'{amount} ₽'


def date_label(value):
    day = date.fromisoformat(value)
    return f'{day.day} {MONTHS[day.month - 1]}'


def create_app(path, dispatcher_password, clock=lambda: datetime.now(MOSCOW), *, store=None):
    if not dispatcher_password:
        raise ValueError('Для диспетчера требуется пароль.')
    root = Path(__file__).parent / 'web'
    app = Flask(__name__, template_folder=str(root / 'templates'), static_folder=str(root / 'static'), static_url_path='/assets')
    store = store or WebStore(path, clock)
    dispatcher_scope = digest(bytes.fromhex(store.cookie_key), dispatcher_password.encode(), 'sha256').hex()
    app.config.update(SECRET_KEY=store.cookie_key, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
                      MAX_CONTENT_LENGTH=12_000, PERMANENT_SESSION_LIFETIME=timedelta(days=30))
    app.jinja_env.filters.update(rubles=rubles, date_label=date_label)
    app.jinja_env.globals.update(states=STATES, vehicles=VEHICLES, live_mode=store.live,
                                hold_label=lambda stamp: datetime.fromtimestamp(stamp, MOSCOW).strftime('%H:%M'))

    @app.before_request
    def protect_forms():
        if request.endpoint == 'static':
            return
        if request.method == 'POST':
            value = request.form.get('csrf', '')
            if not session.get('csrf') or not compare_digest(session['csrf'].encode(), value.encode()):
                abort(403)
        if 'csrf' not in session:
            session.permanent = True
            session['csrf'] = token_urlsafe(24)
            session['owner'] = token_hex(32)

    @app.after_request
    def protect_responses(response):
        if request.endpoint != 'static':
            response.headers['Cache-Control'] = 'no-store'
        response.headers['Content-Security-Policy'] = ("default-src 'self'; frame-ancestors 'none'; "
                                                       "base-uri 'none'; form-action 'self'")
        response.headers['X-Content-Type-Options'] = 'nosniff'
        return response

    def customer_page(error=None):
        return render_template('customer.html', order=store.get(session['owner']), example=EXAMPLE, error=error)

    @app.get('/')
    def customer():
        return customer_page()

    @app.get('/chat/version')
    def version():
        order = store.get(session['owner'])
        return jsonify(revision=order['revision'], hold_expired=bool(order.get('hold_expired')))

    @app.errorhandler(OrderConflict)
    def conflict(error):
        return customer_page(str(error)), 409

    @app.post('/chat/message')
    def message():
        text = request.form.get('text', '').strip()
        if not 1 <= len(text) <= 1000:
            return customer_page('Введите сообщение длиной от 1 до 1000 символов.'), 400
        store.message(session['owner'], text)
        return redirect(url_for('customer'), code=303)

    @app.post('/chat/confirm')
    def confirm():
        version = request.form.get('version', type=int)
        store.confirm(session['owner'], version)
        return redirect(url_for('customer'), code=303)

    @app.route('/checkout/<checkout>', methods=['GET', 'POST'])
    def checkout_page(checkout):
        if store.live:
            abort(404)
        order = store.get(session['owner'])
        if order['checkout'] != checkout:
            abort(404)
        if request.method == 'POST':
            result = request.form.get('result')
            if result not in {'on_time', 'late'}:
                abort(400)
            try:
                store.pay(session['owner'], checkout, late=result == 'late')
            except LookupError:
                abort(404)
            return redirect(url_for('customer'), code=303)
        return render_template('checkout.html', order=order)

    @app.post('/chat/status')
    def refresh_payment():
        if not store.live:
            abort(404)
        store.refresh_payment(session['owner'])
        return redirect(url_for('customer'), code=303)

    @app.post('/chat/offer')
    def answer_offer():
        decision = request.form.get('decision')
        if decision not in {'accept', 'decline'}:
            abort(400)
        store.answer_offer(session['owner'], request.form.get('offer'), decision)
        return redirect(url_for('customer'), code=303)

    @app.route('/dispatch/login', methods=['GET', 'POST'])
    def login():
        if request.method == 'POST':
            if not compare_digest(request.form.get('password', '').encode(), dispatcher_password.encode()):
                return render_template('login.html', error='Пароль не подошёл.'), 401
            session['dispatcher'] = dispatcher_scope
            session['csrf'] = token_urlsafe(24)
            return redirect(url_for('dispatch'), code=303)
        return render_template('login.html')

    @app.post('/dispatch/logout')
    def logout():
        session.pop('dispatcher', None)
        session['csrf'] = token_urlsafe(24)
        return redirect(url_for('login'), code=303)

    @app.get('/dispatch')
    def dispatch():
        if not compare_digest(session.get('dispatcher', ''), dispatcher_scope):
            return redirect(url_for('login'))
        today = clock().astimezone(MOSCOW).date()
        try:
            day = date.fromisoformat(request.args.get('day', today.isoformat())).isoformat()
        except ValueError:
            abort(400)
        cells, orders, exceptions = store.dispatch(day)
        return render_template('dispatch.html', day=day, hours=HOURS, cells=cells,
                               orders=orders, exceptions=exceptions)

    return app


def main():
    parser = argparse.ArgumentParser(description='Веб-интерфейс городских перевозок')
    parser.add_argument('--port', type=int, default=8000)
    parser.add_argument('--db', type=Path)
    parser.add_argument('--live', action='store_true', help='использовать тестовый магазин ЮKassa')
    parser.add_argument('--session-db', type=Path, help='SQLite для истории веб-чата в режиме --live')
    parser.add_argument('--profile', type=Path, help='JSON-профиль тарифов в режиме --live')
    args = parser.parse_args()
    if args.live:
        from dotenv import load_dotenv

        load_dotenv(Path(__file__).with_name('.env'), interpolate=False)
    password = os.environ.get('WEB_DISPATCHER_PASSWORD')
    if not password:
        password = token_urlsafe(18)
        print(f'Пароль диспетчера для этого запуска: {password}', flush=True)
    if not args.live:
        create_app(args.db or Path('web-ui.sqlite3'), password).run(host='127.0.0.1', port=args.port)
        return

    from gigachat_parser import configured_parser
    from main import configured_yookassa, read_pricing
    from orders import OrderError, Orders
    from payments import PaymentError, Payments
    from web_live import LiveWebStore

    path = args.db or Path('payments.sqlite3')
    sessions = args.session_db or path.with_name(f'{path.stem}-web.sqlite3')
    clock = lambda: datetime.now(MOSCOW)
    try:
        payments = Payments(path, configured_yookassa(require_mcp=True))
        orders = Orders(path, read_pricing(args.profile), clock=clock)
        with configured_parser() as model:
            store = LiveWebStore(sessions, orders, payments, model, clock)
            create_app(sessions, password, clock, store=store).run(host='127.0.0.1', port=args.port)
    except (OrderError, PaymentError, ValueError) as exc:
        parser.exit(1, f'{exc}\n')


if __name__ == '__main__':
    main()
