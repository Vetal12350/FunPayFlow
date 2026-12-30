"""Official FunPay API order feed: offline, answers shaped like the published spec."""
import log_isolation
import json
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import FunPayAPI
import requests

from funpayflow import funpay, order_feed
from funpayflow.runtime_events import critical_snapshot, hydrate_critical

STATUS = FunPayAPI.types.OrderStatuses
TYPES = FunPayAPI.enums.EventTypes
UPDATES = {"objects": [{"type": "events", "id": 7, "tag": "t1", "data": True}]}
QUIET = {"objects": []}


def api_order(uid="ENHZGW8Q", status="paid", **extra):
    return {uid: {"order_uid": uid, "game": {"game_id": 1, "name": "Telegram"},
                  "section": {"type_id": "lot", "local_id": 8},
                  "buyer": {"user_id": 2, "name": "Buyer"}, "seller": {"user_id": 7, "name": "Me"},
                  "currency": "USD", "amount": "1.20", "created_at": "2026-02-24T15:35:40Z",
                  "status": status, "role": "seller", "chat": {"node_name": "users-2-7"},
                  "description": "50 звёзд, 2 шт.",
                  "type_data": {"node": {"node_id": 8, "name": "Звёзды"}, "offer_id": 1,
                                "secrets": ["SECRET-KEY"]}, **extra}}


def event(kind="order.paid", uid="ENHZGW8Q", role="seller"):
    return {"cursor": "c", "type": kind, "created_at": "2026-02-24T15:38:14Z",
            "order": {"order_uid": uid, "role": role}}


def page(*events, cursor="c1", more=False, expired=False):
    return {"events": list(events), "next_cursor": cursor, "has_more": more, "cursor_expired": expired}


class OrderFeedTests(unittest.TestCase):
    def feed(self, *answers, saved=None):
        self.calls, pending = [], iter(answers)

        def method(verb, path, headers, payload, raise_not_200=False):
            self.calls.append((verb, path, payload))
            answer = next(pending)
            if isinstance(answer, Exception):
                raise answer
            return SimpleNamespace(json=lambda: {"status": "SUCCESS", "data": answer})

        runner = SimpleNamespace(saved_orders=dict(saved or {}))
        runner.update_order = lambda order: runner.saved_orders.__setitem__(order.id, order)
        self.runner = runner
        return order_feed.OrderFeed(SimpleNamespace(id=7, method=method), runner)

    def test_first_read_starts_at_feed_end_then_reports_new_order_once(self):
        feed = self.feed(page(), page(event(), event()), api_order(), page(event()), api_order())
        self.assertEqual(feed.read(UPDATES, 0), [])
        got = feed.read(UPDATES, 15)
        self.assertEqual([e.type for e in got], [TYPES.NEW_ORDER])
        order = got[0].order
        self.assertEqual((order.id, order.status, order.price, order.amount, order.subcategory_name),
                         ("ENHZGW8Q", STATUS.PAID, Decimal("1.20"), 2, "Telegram, Звёзды"))
        self.assertEqual(self.calls[0][1], "api/events/get")
        self.assertEqual(self.calls[1][1], "api/events/get?after=c1")
        self.assertEqual(json.loads(self.calls[2][2])["order_uids"], ["ENHZGW8Q"])
        snapshot = critical_snapshot(got[0])
        self.assertEqual(snapshot.event_id, "order:NEW_ORDER:ENHZGW8Q:PAID")
        self.assertNotIn("SECRET-KEY", json.dumps(snapshot.payload))
        hydrate_critical(snapshot.event_type, snapshot.entity_id, snapshot.payload)
        self.assertEqual(feed.read(UPDATES, 30), [])  # repeated event

    def test_order_known_from_the_page_is_not_announced_again(self):
        known = SimpleNamespace(id="ENHZGW8Q", status=STATUS.PAID, price=1.2, description="other",
                                subcategory_name="Telegram, Звёзды", buyer_id=2, amount=2)
        feed = self.feed(page(event()), api_order(), saved={"ENHZGW8Q": known})
        with patch.object(order_feed.logger, "info") as info:
            self.assertEqual(feed.read(UPDATES, 0), [])
        self.assertIn("отличаются поля: description.", info.call_args[0][0])
        self.assertIs(self.runner.saved_orders["ENHZGW8Q"], known)

    def test_status_change_and_skipped_events(self):
        known = SimpleNamespace(id="ENHZGW8Q", status=STATUS.PAID)
        feed = self.feed(
            page(event("order.closed"), event("order.paid", "AAAAAAAA"), event("order.paid", "BBBBBBBB"),
                 event("order.paid", "CCCCCCCC", role="buyer"), event("order.partially_refunded"),
                 {"type": "chat.future", "cursor": "x"}),
            {**api_order(status="closed"), **api_order("AAAAAAAA", "refunded"),
             **api_order("BBBBBBBB", "new_status")}, saved={"ENHZGW8Q": known})
        got = feed.read(UPDATES, 0)
        self.assertEqual([(e.type, e.order.id, e.order.status) for e in got],
                         [(TYPES.ORDER_STATUS_CHANGED, "ENHZGW8Q", STATUS.CLOSED)])

    def test_failure_pauses_and_retries_the_same_cursor(self):
        feed = self.feed(page(), requests.exceptions.ConnectionError("PRIVATE"), page(event()), api_order())
        feed.read(UPDATES, 0)
        with patch.object(order_feed.logger, "warning") as warning:
            self.assertEqual(feed.read(UPDATES, 15), [])
        self.assertNotIn("PRIVATE", str(warning.call_args))
        self.assertEqual(feed.read(QUIET, 16), [])
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(feed.read(QUIET, 30)), 1)  # no new Runner update needed
        self.assertEqual(self.calls[1], self.calls[2])

    def test_failed_order_request_does_not_lose_the_event(self):
        feed = self.feed(page(event()), ValueError("x"), page(event()), api_order())
        self.assertEqual(feed.read(UPDATES, 0), [])
        self.assertEqual(self.runner.saved_orders, {})
        self.assertEqual(len(feed.read(QUIET, 30)), 1)

    def test_runner_object_tag_and_fallback(self):
        feed = self.feed(page(more=True), page())
        base = {"objects": json.dumps([{"type": "orders_counters"}]), "csrf_token": "x"}

        def tag():
            objects = json.loads(feed.add_to(base)["objects"])
            return objects[1]["tag"] if len(objects) == 2 else None

        self.assertEqual(tag(), "")
        feed.read(UPDATES, 0)
        self.assertEqual(tag(), "")       # pages of this update are not finished
        feed.read(QUIET, 15)
        self.assertEqual(tag(), "t1")
        self.assertIsNone(tag())          # that poll failed: the next one goes without our object
        self.assertEqual(tag(), "t1")
        feed.read({"objects": [{"type": "events", "id": 7, "data": False}]}, 30)
        self.assertIsNone(tag())
        sending = {"objects": json.dumps([{"type": "chat_node"}])}
        self.assertIs(self.feed().add_to(sending), sending)


class ClientHeaderTests(unittest.TestCase):
    def test_header_goes_to_funpay_only(self):
        seen = []

        def original(self, method, url, **kwargs):
            seen.append(kwargs.get("headers") or {})
            return SimpleNamespace(cookies=requests.cookies.RequestsCookieJar())

        with patch.object(requests.sessions.Session, "request", original), \
                patch.object(funpay, "_funpay_cookie_patch_applied", False):
            funpay._apply_funpay_cookie_patch()
            requests.get("https://funpay.com/api/events/get")
            requests.get("https://example.com/")
        self.assertRegex(seen[0]["FunPay-Client"], r"\AFunPayFlow/\d+\.\d+\.\d+\Z")
        self.assertNotIn("FunPay-Client", seen[1])


if __name__ == "__main__":
    unittest.main()
