import asyncio
import tempfile
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock

from controllers.generic.pmm_mister_apollo import PMMisterApollo, PMMisterApolloConfig
from hummingbot.core.data_type.common import TradeType
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.controllers.order_budget import OrderBudgetGuard
from hummingbot.strategy_v2.models.executor_actions import CancelTakeProfitAction


class TestPMMisterApolloOrderBudget(TestCase):
    def setUp(self):
        OrderBudgetGuard.reset()

    def tearDown(self):
        OrderBudgetGuard.reset()

    def _make_controller(self, **config_overrides) -> PMMisterApollo:
        config_kwargs = dict(
            id="apollo-test",
            connector_name="binance",
            trading_pair="BTC-USDT",
            min_order_amount_quote=Decimal("10"),
            no_budget_retry_seconds=300,
        )
        config_kwargs.update(config_overrides)
        config = PMMisterApolloConfig(**config_kwargs)
        market_data_provider = MagicMock(spec=MarketDataProvider)
        market_data_provider.time.return_value = 100
        controller = PMMisterApollo(
            config=config,
            market_data_provider=market_data_provider,
            actions_queue=AsyncMock(spec=asyncio.Queue),
        )
        controller.executors_info = []
        return controller

    def test_notional_below_minimum_is_skipped_and_equal_notional_is_allowed(self):
        controller = self._make_controller()
        self.assertIsNone(controller.get_executor_config("buy_0", Decimal("10"), Decimal("0.9")))
        created = controller.get_executor_config("sell_0", Decimal("10"), Decimal("1"))
        self.assertIsNotNone(created)
        self.assertEqual(created.min_order_amount_quote, Decimal("10"))
        self.assertEqual(created.no_budget_retry_seconds, 300)
        self.assertEqual(created.controller_id, "apollo-test")

    def test_budget_pause_blocks_only_the_failed_side(self):
        controller = self._make_controller()
        OrderBudgetGuard.note_no_budget("apollo-test", 100, 300, "insufficient balance", side=TradeType.BUY)
        self.assertIsNone(controller.get_executor_config("buy_0", Decimal("10"), Decimal("2")))
        self.assertIsNotNone(controller.get_executor_config("sell_0", Decimal("10"), Decimal("2")))

        OrderBudgetGuard.note_fill("apollo-test", side=TradeType.BUY)
        self.assertIsNotNone(controller.get_executor_config("buy_0", Decimal("10"), Decimal("2")))

    def test_yaml_strings_parse(self):
        controller = self._make_controller(
            min_order_amount_quote="12.5",
            no_budget_retry_seconds="45",
        )
        self.assertEqual(controller.config.min_order_amount_quote, Decimal("12.5"))
        self.assertEqual(controller.config.no_budget_retry_seconds, 45)

    def test_zero_minimum_keeps_small_orders(self):
        controller = self._make_controller(min_order_amount_quote=Decimal("0"))
        self.assertIsNotNone(controller.get_executor_config("buy_0", Decimal("10"), Decimal("0.01")))

    def test_paused_side_waits_for_funds_then_places_one_order(self):
        controller = self._make_controller()
        OrderBudgetGuard.note_no_budget(
            "apollo-test", 100, 300, "insufficient balance", side=TradeType.BUY,
        )
        short = MagicMock()
        short.amount = Decimal("0")
        funded = MagicMock()
        funded.amount = Decimal("2")
        checker = MagicMock()
        checker.adjust_candidates.side_effect = [[short], [short], [funded]]
        controller.market_data_provider.connectors = {
            "binance": MagicMock(budget_checker=checker),
        }

        self.assertIsNone(controller.get_executor_config("buy_0", Decimal("10"), Decimal("2")))
        self.assertIsNone(controller.get_executor_config("buy_0", Decimal("10"), Decimal("2")))
        self.assertTrue(OrderBudgetGuard.is_paused("apollo-test", 100, side=TradeType.BUY))

        created = controller.get_executor_config("buy_0", Decimal("10"), Decimal("2"))
        self.assertIsNotNone(created)
        self.assertFalse(OrderBudgetGuard.is_paused("apollo-test", 100, side=TradeType.BUY))
        self.assertIsNone(controller.get_executor_config("buy_1", Decimal("10"), Decimal("2")))
        self.assertIsNotNone(controller.get_executor_config("sell_0", Decimal("10"), Decimal("2")))

    def test_budget_state_reloads_after_save(self):
        OrderBudgetGuard.note_no_budget(
            "apollo-test", 100, 300, "insufficient balance", side=TradeType.BUY,
        )
        path = Path(tempfile.mkdtemp()) / "order_budget_state.json"
        OrderBudgetGuard.save(path)
        OrderBudgetGuard.reset()
        self.assertFalse(OrderBudgetGuard.is_paused("apollo-test", 100, side=TradeType.BUY))
        OrderBudgetGuard.load(path)
        self.assertTrue(OrderBudgetGuard.is_paused("apollo-test", 100, side=TradeType.BUY))
        path.unlink(missing_ok=True)

    def _add_tp(self, controller, executor_id, entry_side, price):
        controller.executors_info.append(SimpleNamespace(
            id=executor_id,
            config=SimpleNamespace(side=entry_side),
            is_active=True,
            is_trading=True,
            custom_info={
                "take_profit_order_open": True,
                "take_profit_order_price": str(price),
                "no_budget_tp_cancel_requested": False,
            },
        ))

    def test_no_budget_cancels_the_farthest_same_side_take_profit(self):
        controller = self._make_controller(no_budget_tp_cancel_distance_pct=Decimal("0.05"))
        controller.market_data_provider.get_price_by_type.return_value = Decimal("100")
        OrderBudgetGuard.note_no_budget(
            "apollo-test", 100, 300, "buy budget", side=TradeType.BUY,
        )
        self._add_tp(controller, "near-buy-tp", TradeType.SELL, Decimal("90"))
        self._add_tp(controller, "far-buy-tp", TradeType.SELL, Decimal("80"))
        self._add_tp(controller, "sell-tp", TradeType.BUY, Decimal("130"))

        action = controller.get_no_budget_tp_cancel_action()

        self.assertIsInstance(action, CancelTakeProfitAction)
        self.assertEqual(action.executor_id, "far-buy-tp")
        self.assertIsNone(controller.get_no_budget_tp_cancel_action())

    def test_take_profit_inside_the_cancel_distance_is_kept(self):
        controller = self._make_controller(no_budget_tp_cancel_distance_pct=Decimal("0.05"))
        controller.market_data_provider.get_price_by_type.return_value = Decimal("100")
        OrderBudgetGuard.note_no_budget(
            "apollo-test", 100, 300, "buy budget", side=TradeType.BUY,
        )
        self._add_tp(controller, "close-buy-tp", TradeType.SELL, Decimal("96"))
        self.assertIsNone(controller.get_no_budget_tp_cancel_action())

    def test_unusable_notional_does_not_raise(self):
        allowed, reason = OrderBudgetGuard.check_minimum("apollo-test", Decimal("1"), None, Decimal("0"))
        self.assertTrue(allowed)
        self.assertIsNone(reason)
        allowed, reason = OrderBudgetGuard.check_minimum("apollo-test", Decimal("1"), None, Decimal("10"))
        self.assertFalse(allowed)
        self.assertIn("not a usable number", reason)
