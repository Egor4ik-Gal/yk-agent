import asyncio
import base64
import json
import logging
from urllib.request import Request, urlopen
from uuid import uuid4

from payments import PAYMENT_ID, PAYMENT_STATUSES, Payment, PaymentError, payment_description, payment_from_json


logger = logging.getLogger(__name__)
MCP_URL = 'https://mcp.yookassa.ru'
API_URL = 'https://api.yookassa.ru/v3/payments/'
REQUIRED_TOOLS = {'create_payment', 'get_payment'}


class YooKassa:
    def __init__(self, token, shop_id=None, secret=None):
        self.token = token
        self.auth = None
        if shop_id and secret:
            self.auth = base64.b64encode(f'{shop_id}:{secret}'.encode()).decode('ascii')

    async def _session_action(self, name=None, arguments=None):
        import httpx
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        async with httpx.AsyncClient(headers={'Authorization': f'Bearer {self.token}'}, timeout=15) as client:
            async with streamable_http_client(MCP_URL, http_client=client) as (reader, writer, _):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    names = set()
                    cursor = None
                    while True:
                        listing = await session.list_tools(cursor=cursor)
                        names.update(tool.name for tool in listing.tools)
                        cursor = listing.nextCursor
                        if not cursor or REQUIRED_TOOLS <= names:
                            break
                    if not REQUIRED_TOOLS <= names:
                        raise PaymentError('MCP не объявил инструменты создания и чтения платежа.')
                    if name is None:
                        return sorted(REQUIRED_TOOLS)
                    result = await session.call_tool(name, arguments)
                    if result.isError:
                        raise PaymentError('ЮKassa отклонила вызов MCP.')
                    payload = result.structuredContent
                    if payload is None:
                        content = [item.text for item in result.content if item.type == 'text']
                        if len(content) != 1:
                            raise PaymentError('MCP вернул неожиданный формат ответа.')
                        payload = json.loads(content[0])
                    payment = payment_from_json(payload)
                    status = payment.status if payment.status in PAYMENT_STATUSES else 'unknown'
                    logger.info('MCP %s: %s', name, status)
                    return payment

    def _mcp(self, name=None, arguments=None):
        async def run():
            async with asyncio.timeout(30):
                return await self._session_action(name, arguments)

        try:
            return asyncio.run(run())
        except PaymentError:
            raise
        except Exception as exc:
            raise PaymentError('Не удалось завершить запрос MCP ЮKassa.') from exc

    def check_tools(self):
        return self._mcp()

    def create(self, quote):
        whole, fractional = divmod(quote.advance, 100)
        return self._mcp('create_payment', {
            'amount': {'value': f'{whole}.{fractional:02}', 'currency': 'RUB'},
            'description': payment_description(quote.order_id, quote.version),
        })

    def read(self, payment_id):
        return self._mcp('get_payment', {'id': payment_id})

    def verify(self, payment_id):
        if self.auth is None:
            raise PaymentError('Для REST-сверки требуются ID и API-ключ магазина.')
        if not isinstance(payment_id, str) or not PAYMENT_ID.fullmatch(payment_id):
            raise PaymentError('Некорректный ID платежа.')
        request = Request(API_URL + payment_id, headers={'Authorization': f'Basic {self.auth}'})
        try:
            with urlopen(request, timeout=15) as response:
                payment = payment_from_json(json.load(response))
        except (OSError, ValueError) as exc:
            raise PaymentError('REST API ЮKassa не ответил на запрос сверки.') from exc
        status = payment.status if payment.status in PAYMENT_STATUSES else 'unknown'
        logger.info('REST GET платежа: %s', status)
        return payment


class DemoGateway:
    def __init__(self):
        self.payments = {}

    def create(self, quote):
        payment_id = f'demo-{uuid4().hex}'
        self.payments[payment_id] = Payment(payment_id, 'pending', quote.advance, 'RUB',
                                            f'https://example.invalid/pay/{payment_id}', True)
        return self.payments[payment_id]

    def read(self, payment_id):
        return self.payments[payment_id]

    verify = read

    def simulate(self, payment_id):
        pending = self.payments[payment_id]
        self.payments[payment_id] = Payment(payment_id, 'succeeded', pending.amount, 'RUB', test=True)
