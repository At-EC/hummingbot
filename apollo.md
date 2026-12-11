# pmm_mister_apollo

`pmm_mister_apollo` is `pmm_mister` plus a check that skips a new level when its expected limit take-profit would rest too close to an open take-profit on the same side. Other levels still place.

Set `controller_name` to `pmm_mister_apollo`.

A buy entry's take-profit is a sell. A sell entry's take-profit is a buy. Only that close side is compared. Market take-profits are not checked, because they have no resting price.

Distance is `abs(new_price - open_price) / open_price`. A new level is skipped when that ratio is strictly less than the gap below.

A limit-maker take-profit is checked at the price the executor will rest: a sell is not below the best ask, and a buy is not above the best bid.

## Settings

### `tp_order_distance_tolerance_pct`

| | |
|---|---|
| Default | `0` |
| Range | `0` inclusive to `1` exclusive |
| Live update | yes |

Normal gap around an open take-profit. It applies on both sides of every open take-profit, and on the far side of the two inner orders described below.

`0` turns this gap off.

`0.001` means 0.1%. A new take-profit within 0.1% of an open one on the same side is skipped.

### `tp_order_middle_closed_side_distance_tolerance_pct`

| | |
|---|---|
| Default | `0` |
| Range | `0` inclusive to `1` exclusive |
| Live update | yes |

Gap used only on the side that faces the middle, and only for these two open orders:

- **Lowest buy-entry take-profit**: the lowest open sell take-profit. The middle is below it. The side above it stays on `tp_order_distance_tolerance_pct`.
- **Highest sell-entry take-profit**: the highest open buy take-profit. The middle is above it. The side below it stays on `tp_order_distance_tolerance_pct`.

`0` does not open a hole. That middle-facing side keeps `tp_order_distance_tolerance_pct`.

Set this above `0` to use a different gap on that one side. A smaller value lets a new take-profit sit closer to the inner order, toward the middle. A larger value keeps it farther away. Every other open take-profit still uses `tp_order_distance_tolerance_pct` on both sides.

## Example

```yaml
controller_name: pmm_mister_apollo
controller_type: generic
tp_order_distance_tolerance_pct: '0.001'
tp_order_middle_closed_side_distance_tolerance_pct: '0.0005'
```

With these values, a normal open take-profit blocks 0.1% on both sides. The lowest sell take-profit blocks 0.05% below it and 0.1% above it. The highest buy take-profit blocks 0.05% above it and 0.1% below it.

## Per-level take profit

`take_profit` is the base distance for every level. `buy_take_profit_pct` and `sell_take_profit_pct` scale it per entry level, in the same order as `buy_spreads` and `sell_spreads`.

| | |
|---|---|
| Default | one `1` for each spread on that side |
| Range | each value greater than `0` |
| Live update | yes |
| Length | one value per spread on that side |

`1` keeps the full `take_profit`. `0.5` uses half of it. A buy at level 0 with `take_profit: 0.0001` and `buy_take_profit_pct: [1, 0.5]` rests its take-profit `0.0001` above the entry. Buy level 1 rests it `0.00005` above the entry. Sell levels use `sell_take_profit_pct` the same way.

A sell take-profit price is `entry * (1 - distance)`. A sell fraction that makes `take_profit * fraction` reach 1 or more is rejected, because that order would rest at or below zero. Each value must be a finite number.

The level's scaled distance is also the price used by the take-profit gap check. `global_take_profit` is separate and still closes the whole position.

```yaml
take_profit: '0.0001'
buy_spreads: '0.0005,0.001'
buy_amounts_pct: '1,1'
buy_take_profit_pct:
  - 1
  - 0.5
sell_take_profit_pct:
  - 1
```

## Stop and start

`hbot stop` leaves a position executor's entry and take-profit on the exchange. Their order ids, executor config, and budget pause are saved. The next start reloads that executor and tracks the same orders instead of placing a second set. A take-profit that filled or was cancelled while the bot was down is not quoted again. A refresh while the bot is running still cancels the resting order it is replacing.

## Order size and budget

### `min_order_amount_quote`

| | |
|---|---|
| Default | `0` |
| Range | `0` or greater |
| Live update | yes |

Minimum quote notional, `abs(amount * price)`. A level below it is skipped. A notional equal to the minimum is allowed. The same check runs again before the position executor sends the entry or the limit take-profit. `0` turns the check off.

A skipped level is not cancelled and is not disabled. A later tick places it when the notional is large enough. Other levels are not affected.

### `no_budget_retry_seconds`

| | |
|---|---|
| Default | `300` |
| Range | `1` or greater |
| Live update | yes |

After a confirmed budget or balance error, that order side waits this many seconds before a new entry or take-profit. The other side is not paused.

The wait starts when the error text contains one of: `no budget`, `not enough budget`, `insufficient balance`, `insufficient funds`, `balance is insufficient`, or `-2010`. Other errors do not pause.

A fill on the paused side clears the wait immediately. Otherwise it ends at `paused_at + no_budget_retry_seconds`. While the wait is active, that side does not create another executor and does not send another entry or take-profit, so orders do not pile up.

If the balance check reports a shortage and a later check shows the account can fund the order, the wait ends and one order on that side is sent. Further orders on that side wait until that order fills or fails, so a thin balance does not open every level at once. The other side is not held. A balance check that never reports the shortage does not clear the wait early, so a failed order is not retried on every tick. The pause is kept in memory for this controller only and is cleared on restart. Cancels, refreshes, and a global risk close are not paused.

```yaml
min_order_amount_quote: '10'
no_budget_retry_seconds: 300
no_budget_tp_cancel_distance_pct: '0.05'
```

### `no_budget_tp_cancel_distance_pct`

| | |
|---|---|
| Default | `0` |
| Range | `0` inclusive to `1` exclusive |
| Live update | yes |

When an entry side has no budget, cancel one open take-profit on that same order side if it is farther than this fraction from the mid price. A buy that cannot be funded can cancel the farthest buy take-profit. A sell that cannot be funded can cancel the farthest sell take-profit. The filled position is kept and that take-profit is not replaced. `0` disables the cancel. Only one take-profit is cancelled for each budget pause.
