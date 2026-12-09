import asyncio
import tempfile
from decimal import Decimal
from pathlib import Path
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock

from controllers.generic.pmm_mister_apollo import PMMisterApollo, PMMisterApolloConfig
from hummingbot.core.data_type.common import TradeType
from hummingbot.data_feed.market_data_provider import MarketDataProvider
from hummingbot.strategy_v2.controllers.order_budget import OrderBudgetGuard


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

    def test_unusable_notional_does_not_raise(self):
        allowed, reason = OrderBudgetGuard.check_minimum("apollo-test", Decimal("1"), None, Decimal("0"))
        self.assertTrue(allowed)
        self.assertIsNone(reason)
        allowed, reason = OrderBudgetGuard.check_minimum("apollo-test", Decimal("1"), None, Decimal("10"))
        self.assertFalse(allowed)
        self.assertIn("not a usable number", reason)
