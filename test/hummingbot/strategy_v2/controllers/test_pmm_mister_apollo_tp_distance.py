import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, MagicMock

from controllers.generic.pmm_mister_apollo import PMMisterApollo, PMMisterApolloConfig
from hummingbot.core.data_type.common import OrderType, TradeType
from hummingbot.data_feed.market_data_provider import MarketDataProvider


class TestPMMisterApolloTpDistance(TestCase):
    def _make_controller(self, **config_overrides) -> PMMisterApollo:
        config_kwargs = dict(
            id="test",
            connector_name="binance",
            trading_pair="BTC-USDT",
            take_profit=Decimal("0.01"),
            tp_order_distance_tolerance_pct=Decimal("0.001"),
        )
        config_kwargs.update(config_overrides)
        config = PMMisterApolloConfig(**config_kwargs)
        market_data_provider = MagicMock(spec=MarketDataProvider)
        market_data_provider.time.return_value = 0
        controller = PMMisterApollo(
            config=config,
            market_data_provider=market_data_provider,
            actions_queue=AsyncMock(spec=asyncio.Queue),
        )
        controller.executors_info = []
        return controller

    def _add_open_tp(self, controller, entry_side, price):
        controller.executors_info.append(SimpleNamespace(
            config=SimpleNamespace(side=entry_side),
            custom_info={
                "take_profit_order_open": True,
                "take_profit_order_price": str(price),
            },
        ))

    def test_expected_tp_conflicts_with_same_direction_open_tps(self):
        controller = self._make_controller()
        # BUY at 100 expects a SELL take-profit at 101. 100.95 is inside 0.1%.
        self._add_open_tp(controller, TradeType.BUY, Decimal("100.95"))
        self.assertIsNone(controller.get_executor_config("buy_0", Decimal("100"), Decimal("1")))

        controller.executors_info = []
        self._add_open_tp(controller, TradeType.SELL, Decimal("99.05"))
        self.assertIsNone(controller.get_executor_config("sell_0", Decimal("100"), Decimal("1")))

    def test_expected_tp_ignores_opposite_direction_open_tps(self):
        controller = self._make_controller()
        self._add_open_tp(controller, TradeType.SELL, Decimal("100.95"))
        self.assertIsNotNone(controller.get_executor_config("buy_0", Decimal("100"), Decimal("1")))

    def test_nearby_entry_does_not_conflict_when_expected_tp_is_far(self):
        controller = self._make_controller()
        self._add_open_tp(controller, TradeType.BUY, Decimal("100.05"))
        self.assertIsNotNone(controller.get_executor_config("buy_0", Decimal("100"), Decimal("1")))

    def test_zero_tolerance_disables_the_check(self):
        controller = self._make_controller(tp_order_distance_tolerance_pct=Decimal("0"))
        self._add_open_tp(controller, TradeType.BUY, Decimal("101"))
        self.assertIsNotNone(controller.get_executor_config("buy_0", Decimal("100"), Decimal("1")))

    def test_market_take_profit_skips_the_distance_check(self):
        controller = self._make_controller(take_profit_order_type=OrderType.MARKET)
        self._add_open_tp(controller, TradeType.BUY, Decimal("100.95"))
        self.assertIsNotNone(controller.get_executor_config("buy_0", Decimal("100"), Decimal("1")))

    def test_string_entry_side_still_conflicts(self):
        controller = self._make_controller()
        controller.executors_info.append(SimpleNamespace(
            is_active=True,
            config=SimpleNamespace(side="BUY"),
            custom_info={
                "take_profit_order_open": True,
                "take_profit_order_price": "100.95",
            },
        ))
        self.assertIsNone(controller.get_executor_config("buy_0", Decimal("100"), Decimal("1")))

    def test_inactive_or_unreadable_executor_does_not_block(self):
        controller = self._make_controller()
        self._add_open_tp(controller, TradeType.BUY, Decimal("100.95"))
        controller.executors_info[0].is_active = False
        self.assertIsNotNone(controller.get_executor_config("buy_0", Decimal("100"), Decimal("1")))

        controller.executors_info = [SimpleNamespace(
            is_active=True,
            config=SimpleNamespace(side=TradeType.BUY),
            custom_info="not-a-dict",
        )]
        self.assertIsNotNone(controller.get_executor_config("buy_0", Decimal("100"), Decimal("1")))

    def test_yaml_string_tolerance_is_parsed(self):
        controller = self._make_controller(tp_order_distance_tolerance_pct="0.001")
        self.assertEqual(controller.config.tp_order_distance_tolerance_pct, Decimal("0.001"))
        controller = self._make_controller(
            tp_order_middle_closed_side_distance_tolerance_pct="0.0005",
        )
        self.assertEqual(
            controller.config.tp_order_middle_closed_side_distance_tolerance_pct,
            Decimal("0.0005"),
        )

    def test_inner_take_profit_uses_half_gap_only_toward_the_middle(self):
        controller = self._make_controller(
            tp_order_middle_closed_side_distance_tolerance_pct=Decimal("0.0005"),
        )
        # Buy entries place sell take-profits. 100 is the lowest, so it faces the middle
        # from above. 102 is farther away and keeps a full gap on both sides.
        self._add_open_tp(controller, TradeType.BUY, Decimal("100"))
        self._add_open_tp(controller, TradeType.BUY, Decimal("102"))
        sell = TradeType.SELL

        # 0.06% below 100 is inside the full 0.1% gap but outside the 0.05% middle gap.
        self.assertFalse(controller._is_tp_distance_conflict(Decimal("99.94"), sell))
        # 0.04% below 100 is inside the half gap.
        self.assertTrue(controller._is_tp_distance_conflict(Decimal("99.96"), sell))
        # 0.06% above 100 is the far side and still uses the full gap.
        self.assertTrue(controller._is_tp_distance_conflict(Decimal("100.06"), sell))
        # The outer sell take-profit still blocks 0.06% on its middle-facing side.
        self.assertTrue(controller._is_tp_distance_conflict(Decimal("101.9388"), sell))

        controller.executors_info = []
        # Sell entries place buy take-profits. 99 is the highest and faces the middle
        # from below. 98 is farther away.
        self._add_open_tp(controller, TradeType.SELL, Decimal("98"))
        self._add_open_tp(controller, TradeType.SELL, Decimal("99"))
        buy = TradeType.BUY

        self.assertFalse(controller._is_tp_distance_conflict(Decimal("99.0594"), buy))
        self.assertTrue(controller._is_tp_distance_conflict(Decimal("99.0396"), buy))
        self.assertTrue(controller._is_tp_distance_conflict(Decimal("98.9406"), buy))

    def test_unset_middle_gap_keeps_the_normal_gap_toward_the_middle(self):
        controller = self._make_controller()
        self.assertEqual(controller.config.tp_order_middle_closed_side_distance_tolerance_pct, Decimal("0"))
        self._add_open_tp(controller, TradeType.BUY, Decimal("100"))
        # 0.06% below the only sell take-profit is still inside the normal 0.1% gap.
        self.assertTrue(controller._is_tp_distance_conflict(Decimal("99.94"), TradeType.SELL))

    def test_limit_maker_take_profit_uses_the_touch_price(self):
        controller = self._make_controller(take_profit=Decimal("0.01"))
        self._add_open_tp(controller, TradeType.BUY, Decimal("105"))
        # Theoretical sell take-profit for a buy at 100 is 101, which is far from 105.
        self.assertIsNotNone(controller.get_executor_config("buy_0", Decimal("100"), Decimal("1")))
        controller.market_data_provider.get_price_by_type.return_value = Decimal("104.95")
        # A maker sell cannot rest below the best ask, so the order lands next to 105.
        self.assertIsNone(controller.get_executor_config("buy_0", Decimal("100"), Decimal("1")))

    def test_level_take_profit_scales_the_shared_distance(self):
        controller = self._make_controller(
            buy_spreads=[0.0005, 0.001],
            buy_amounts_pct=[1, 1],
            buy_take_profit_pct=[1, Decimal("0.5")],
        )
        # Buy level 0 keeps the full 1% distance: 100 -> 101.
        full = controller.get_executor_config("buy_0", Decimal("100"), Decimal("1"))
        self.assertEqual(full.triple_barrier_config.take_profit, Decimal("0.01"))
        # Buy level 1 uses half: 100 -> 100.5.
        half = controller.get_executor_config("buy_1", Decimal("100"), Decimal("1"))
        self.assertEqual(half.triple_barrier_config.take_profit, Decimal("0.005"))

    def test_scaled_take_profit_is_what_the_gap_check_uses(self):
        controller = self._make_controller(
            buy_spreads=[0.0005, 0.001],
            buy_amounts_pct=[1, 1],
            buy_take_profit_pct=[1, Decimal("0.5")],
        )
        # 101 is the full-distance take-profit, which is far from level 1's 100.5 target.
        self._add_open_tp(controller, TradeType.BUY, Decimal("101"))
        self.assertIsNotNone(controller.get_executor_config("buy_1", Decimal("100"), Decimal("1")))
        controller.executors_info = []
        self._add_open_tp(controller, TradeType.BUY, Decimal("100.5"))
        self.assertIsNone(controller.get_executor_config("buy_1", Decimal("100"), Decimal("1")))

    def test_omitted_take_profit_pct_keeps_every_level_at_full_distance(self):
        config = PMMisterApolloConfig(
            id="test",
            connector_name="binance",
            trading_pair="BTC-USDT",
            buy_spreads=[0.0005, 0.001],
            buy_amounts_pct=[1, 1],
            take_profit=Decimal("0.01"),
        )
        self.assertEqual(config.buy_take_profit_pct, [Decimal("1"), Decimal("1")])
        self.assertEqual(config.get_level_take_profit(TradeType.BUY, 1), Decimal("0.01"))

    def test_take_profit_pct_must_match_spreads_and_stay_positive(self):
        with self.assertRaises(ValueError):
            PMMisterApolloConfig(
                id="test",
                connector_name="binance",
                trading_pair="BTC-USDT",
                buy_spreads=[0.0005, 0.001],
                buy_amounts_pct=[1, 1],
                buy_take_profit_pct=[1],
            )
        with self.assertRaises(ValueError):
            PMMisterApolloConfig(
                id="test",
                connector_name="binance",
                trading_pair="BTC-USDT",
                buy_take_profit_pct=[0],
            )
        with self.assertRaises(ValueError):
            PMMisterApolloConfig(
                id="test",
                connector_name="binance",
                trading_pair="BTC-USDT",
                take_profit=Decimal("0.6"),
                sell_take_profit_pct=[2],
            )

    def test_sell_level_take_profit_scales_below_the_entry(self):
        controller = self._make_controller(
            sell_spreads=[0.0005, 0.001],
            sell_amounts_pct=[1, 1],
            sell_take_profit_pct=[1, Decimal("0.5")],
        )
        half = controller.get_executor_config("sell_1", Decimal("100"), Decimal("1"))
        self.assertEqual(half.triple_barrier_config.take_profit, Decimal("0.005"))
