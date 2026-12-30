"""Seller order events from the official FunPay API (v0.4, early version).

Second source next to the sales page, which the Runner reads first: only what
the page has not shown is reported here. The page stays the fallback, so any
failure here only delays this source.

shortcut: the cursor lives in memory, so orders paid while the bot was off are
not delivered after a restart (as before); store it once that is wanted.
Docs: https://funpay.com/docs/api
"""
from datetime import datetime
from decimal import Decimal
import json
import random
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import FunPayAPI

from . import logger
from .runtime_events import ORDER_ID, ReplayEvent, ReplayOrder

RETRY_INITIAL_SECONDS = 5.0
RETRY_MAX_SECONDS = 300.0
_STATUSES = {"paid": "PAID", "closed": "CLOSED", "refunded": "REFUNDED"}
_EVENTS = {"order.paid", "order.closed", "order.refunded", "order.reopened"}


def _order(data: dict) -> ReplayOrder:
    """The same fields the sales page gives, built from one /orders/get order."""
    created = datetime.fromisoformat(data["created_at"]).astimezone().replace(tzinfo=None)
    description = data["description"]
    return ReplayOrder(
        id=data["order_uid"], status=getattr(FunPayAPI.types.OrderStatuses, _STATUSES[data["status"]]),
        buyer_username=data["buyer"]["name"], buyer_id=data["buyer"]["user_id"], chat_id=None,
        description=description,
        subcategory_name=", ".join(filter(None, (
            data["game"].get("name"), data["type_data"].get("node", {}).get("name")
            or data["type_data"].get("chip", {}).get("name")))),
        price=Decimal(data["amount"]), sum=None, currency=data["currency"],
        amount=FunPayAPI.types.OrderShortcut.parse_amount(SimpleNamespace(description=description)),
        date=created)


class OrderFeed:
    """Caller holds the Account lock; one feed page at most per Runner poll."""

    def __init__(self, account, runner):
        self.account, self.runner = account, runner
        self._tag = ""               # last fully processed `events` tag; None = switched off
        self._pending_tag = None     # set while pages of that update are unread
        self._cursor = None
        self._failures = 0
        self._retry_at = 0.0
        self._asked = False          # the last poll carried our object and was not answered yet

    def add_to(self, payload: dict) -> dict:
        """Ask for the `events` object in the Runner's own poll, not in other runner/ posts."""
        objects = payload.get("objects")
        if self._tag is None or type(objects) is not str or '"orders_counters"' not in objects:
            return payload
        self._asked = not self._asked
        if not self._asked:
            return payload  # the poll with our object failed: this one goes without it
        return {**payload, "objects": json.dumps(
            json.loads(objects) + [{"type": "events", "id": self.account.id, "tag": self._tag}])}

    def read(self, updates: dict, now: float | None = None) -> list:
        now = time.monotonic() if now is None else now
        self._asked = False
        try:
            self._notice(updates)
            if self._pending_tag is None or now < self._retry_at:
                return []
            page = self._call("get", "events/get" + (
                "?" + urlencode({"after": self._cursor}) if self._cursor else ""))
            events = self._page_events(page["events"])
            if page["cursor_expired"]:
                logger.warning("API FunPay: лента событий устарела, часть событий возьмём со страницы продаж.")
            self._cursor = page["next_cursor"]
            if not page["has_more"]:
                self._tag, self._pending_tag = self._pending_tag, None
        except Exception as error:
            # The sales page still delivers orders; never stop the Runner for this source.
            pause = min(RETRY_MAX_SECONDS, RETRY_INITIAL_SECONDS * 2 ** min(self._failures, 6))
            self._failures += 1
            self._retry_at = now + pause * random.uniform(1, 1.2)
            logger.warning(f"API FunPay недоступно ({type(error).__name__}), заказы идут со страницы продаж.")
            return []
        self._failures = 0
        return events

    def _notice(self, updates: dict) -> None:
        for item in updates["objects"]:
            if item.get("type") != "events" or str(item.get("id")) != str(self.account.id):
                continue
            if item.get("data") is False:
                self._tag = self._pending_tag = None
                logger.warning("API FunPay: лента событий отключена до перезапуска бота.")
            elif self._pending_tag is None:
                self._pending_tag = item["tag"]

    def _call(self, method: str, path: str, body: dict | None = None):
        headers = {"accept": "application/json", "accept-language": "ru"}
        if body is not None:
            headers["content-type"] = "application/json"
        response = self.account.method(method, "api/" + path, headers,
                                       {} if body is None else json.dumps(body), raise_not_200=True)
        answer = response.json()
        if answer["status"] != "SUCCESS":
            raise ValueError("Unsuccessful FunPay API answer.")
        return answer["data"]

    def _page_events(self, rows: list) -> list:
        rows = [row for row in rows if row["type"] in _EVENTS and row["order"]["role"] == "seller"]
        uids = list(dict.fromkeys(row["order"]["order_uid"] for row in rows))
        orders = {}
        for start in range(0, len(uids), 100):
            orders.update(self._call("post", "orders/get", {
                "order_uids": uids[start:start + 100], "include": ["details", "users"]}))
        types = FunPayAPI.enums.EventTypes
        result = {}
        for row in rows:
            data = orders.get(row["order"]["order_uid"])
            if (data is None or data["role"] != "seller" or data["status"] not in _STATUSES
                    or not ORDER_ID.fullmatch(data["order_uid"])):
                continue
            if data["order_uid"] in result:
                continue  # one report per page: every row of an order shows its current state
            order = _order(data)
            known = self.runner.saved_orders.get(order.id)
            if known is None and row["type"] == "order.paid":
                if data["status"] != "paid":
                    continue  # already closed or refunded: nothing to deliver
                kind = types.NEW_ORDER
            elif known is None or known.status != order.status:
                kind = types.ORDER_STATUS_CHANGED
            else:
                _compare(known, order)
                continue
            logger.info("API FunPay: событие заказа получено раньше страницы продаж.")
            result[order.id] = ReplayEvent(kind, order)
        for event in result.values():
            # Only after the whole page parsed: from here the sales page stays silent about them.
            self.runner.update_order(event.order)
        return list(result.values())


def _compare(page, order) -> None:
    """Evidence for dropping the sales page later: names of differing fields, never values."""
    if isinstance(page, ReplayOrder):
        return
    differs = [name for name in ("description", "subcategory_name", "buyer_id", "amount")
               if getattr(page, name, None) != getattr(order, name)]
    if Decimal(str(page.price)) != order.price:
        differs.append("price")
    logger.info("API FunPay: заказ сверен со страницей продаж, "
                + (f"отличаются поля: {', '.join(differs)}." if differs else "всё совпадает."))
