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
