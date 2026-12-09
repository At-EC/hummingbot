import json
import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

from hummingbot.core.data_type.common import TradeType


class OrderBudgetGuard:
    """Process-local order budget state isolated by controller ID.

    A pause lives only in memory. A fill on that side clears it immediately.
    Otherwise it lasts until ``resume_at``. Restarting the process clears it.
    """

    _states = {}
    _state_path = Path("data") / "order_budget_state.json"
    _error_tokens = (
        "no budget",
        "not enough budget",
        "insufficient balance",
        "insufficient funds",
        "balance is insufficient",
        "-2010",
    )

    @classmethod
    def reset(cls, controller_id=None):
        """Drop stored pauses.

        Args:
            controller_id: Controller to clear. ``None`` clears every controller.

        Returns:
            ``None``.
        """
        if controller_id is None:
            cls._states.clear()
        else:
            cls._states.pop(controller_id, None)

    @classmethod
    def is_no_budget_error(cls, message):
        """Report whether an exchange error is a budget or balance failure.

        Args:
            message: Exchange error text. Empty text is not a budget error.

        Returns:
            ``True`` when the text matches a known budget or balance failure.
        """
        normalized = (message or "").lower()
        return any(token in normalized for token in cls._error_tokens)

    @classmethod
    def _pauses(cls, state, now, side=None, active_only=True):
        pauses = state.get("pauses", {})
        keys = list(pauses) if side is None else [side, None]
        selected = [pauses[key] for key in keys if key in pauses]
        if active_only:
            selected = [pause for pause in selected if now < pause["resume_at"]]
        return selected

    @classmethod
    def is_paused(cls, controller_id, now, side=None):
        """Report whether new orders on ``side`` must wait.

        Args:
            controller_id: Controller whose pause to read.
            now: Current timestamp in seconds.
            side: Order side to check. ``None`` checks every stored pause.
                A side also matches a pause that was stored without a side.

        Returns:
            ``True`` when a matching pause has not reached its resume time.
        """
        state = cls._states.get(controller_id, {})
        return bool(cls._pauses(state, now, side=side))

    @classmethod
    def note_no_budget(cls, controller_id, now, retry_seconds, message, side=None):
        """Start or replace the pause for one side.

        Args:
            controller_id: Controller that hit the budget error.
            now: Current timestamp in seconds.
            retry_seconds: How long the pause lasts unless a fill clears it.
            message: Exchange error text to keep for status.
            side: Order side that failed. ``None`` pauses every side.

        Returns:
            ``None``.
        """
        pause = {
            "paused_at": now,
            "resume_at": now + retry_seconds,
            "last_error": message,
            "side": side,
        }
        state = cls._states.setdefault(controller_id, {})
        state.setdefault("pauses", {})[side] = pause
        pause["saw_shortage"] = False
        state.pop("resume_owner", None)
        state.pop("resume_side", None)
        state.update({
            "paused_at": now,
            "resume_at": now + retry_seconds,
            "last_error": message,
        })

    @classmethod
    def observe_budget(cls, controller_id, now, side=None, sufficient: Optional[bool] = None) -> bool:
        """Update a pause from a balance check, without sending an order.

        A pause does not clear on the first sufficient reading. The balance check must
        report a shortage first, then a later sufficient reading clears that side. This
        stops a retry on every tick when the checker cannot see the shortage, and still
        sends the order once funds actually appear. The timer remains the fallback.

        Args:
            controller_id: Controller whose pause to update.
            now: Current timestamp in seconds. Unused except to ignore an expired pause.
            side: Order side being checked.
            sufficient: ``True`` when the account can fund the order, ``False`` when it
                cannot, and ``None`` when the balance is unknown.

        Returns:
            ``True`` when this call cleared the pause because funds returned after a shortage.
        """
        if not cls.is_paused(controller_id, now, side=side):
            return False
        state = cls._states.get(controller_id, {})
        pauses = state.get("pauses", {})
        if side in pauses:
            key = side
        elif side is None and None in pauses:
            key = None
        else:
            return False
        if sufficient is False:
            pauses[key]["saw_shortage"] = True
            return False
        if sufficient is not True:
            return False
        # Only this side resumes. A buy recovery does not release a sell pause.
        if not pauses[key].get("saw_shortage"):
            return False
        pauses.pop(key, None)
        state["resume_at"] = None
        state["resume_side"] = side
        state["resume_owner"] = None
        return True

    @classmethod
    def resume_blocks(cls, controller_id, side, owner_id=None) -> bool:
        """Report whether this side must wait for the one order already resumed.

        Args:
            controller_id: Controller that resumed from a budget pause.
            side: Order side to create or send.
            owner_id: Executor allowed to send the resumed order. ``None`` for a
                caller that has not been chosen yet.

        Returns:
            ``True`` when another order already owns the resume and this caller must wait.
        """
        state = cls._states.get(controller_id, {})
        if state.get("resume_side") != side:
            return False
        owner = state.get("resume_owner")
        return owner is not None and owner != owner_id

    @classmethod
    def claim_resume(cls, controller_id, side, owner_id) -> bool:
        """Reserve the single post-pause order for ``owner_id``.

        Args:
            controller_id: Controller that resumed from a budget pause.
            side: Order side being sent.
            owner_id: Executor id that will send the order.

        Returns:
            ``True`` when this owner may send. ``False`` when another owner already claimed it.
            Callers outside a resume always get ``True``.
        """
        state = cls._states.get(controller_id, {})
        if state.get("resume_side") != side:
            return True
        owner = state.get("resume_owner")
        if owner is None:
            state["resume_owner"] = owner_id
            return True
        return owner == owner_id

    @classmethod
    def clear_resume_if_owner_inactive(cls, controller_id, active_ids):
        """Drop a resume reservation whose executor is no longer running.

        Args:
            controller_id: Controller that owns the reservation.
            active_ids: Ids of executors that are still active.

        Returns:
            ``None``.
        """
        state = cls._states.get(controller_id)
        if not state:
            return
        owner = state.get("resume_owner")
        if owner and owner not in active_ids:
            state.pop("resume_owner", None)
            state.pop("resume_side", None)

    @classmethod
    def note_fill(cls, controller_id, side=None):
        """Clear a pause because an order on that side filled.

        Args:
            controller_id: Controller that received the fill.
            side: Filled order side. ``None`` clears every pause.
                A sided fill also clears a pause that was stored without a side.

        Returns:
            ``None``.
        """
        state = cls._states.setdefault(controller_id, {})
        pauses = state.setdefault("pauses", {})
        if side is None:
            pauses.clear()
        else:
            pauses.pop(side, None)
            pauses.pop(None, None)
        state["resume_at"] = None
        state.pop("resume_owner", None)
        state.pop("resume_side", None)

    @classmethod
    def save(cls, path=None):
        """Write the in-memory pauses so the next process can reload them.

        Args:
            path: File to write. Defaults to ``data/order_budget_state.json``.

        Returns:
            ``None``.
        """
        target = Path(path) if path is not None else cls._state_path
        payload = {}
        for controller_id, state in cls._states.items():
            pauses = {}
            for side, pause in state.get("pauses", {}).items():
                key = "ALL" if side is None else getattr(side, "name", str(side))
                stored = dict(pause)
                stored["side"] = key
                pauses[key] = stored
            payload[controller_id] = {
                "pauses": pauses,
                "last_error": state.get("last_error"),
                "last_skip_reason": state.get("last_skip_reason"),
                "resume_side": getattr(state.get("resume_side"), "name", None),
                "resume_owner": state.get("resume_owner"),
            }
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(json.dumps(payload))
        temporary.replace(target)

    @classmethod
    def load(cls, path=None):
        """Replace the in-memory pauses with the last saved file.

        Args:
            path: File to read. Defaults to ``data/order_budget_state.json``.

        Returns:
            ``None``. A missing file leaves the current memory state unchanged.
        """
        target = Path(path) if path is not None else cls._state_path
        if not target.exists():
            return
        payload = json.loads(target.read_text())
        loaded = {}
        for controller_id, state in payload.items():
            pauses = {}
            for key, pause in state.get("pauses", {}).items():
                side = None if key == "ALL" else TradeType[key]
                stored = dict(pause)
                stored["side"] = side
                pauses[side] = stored
            resume_name = state.get("resume_side")
            loaded[controller_id] = {
                "pauses": pauses,
                "last_error": state.get("last_error"),
                "last_skip_reason": state.get("last_skip_reason"),
                "resume_side": None if resume_name is None else TradeType[resume_name],
                "resume_owner": state.get("resume_owner"),
            }
        cls._states = loaded

    @classmethod
    def now(cls) -> float:
        """Return the wall-clock second used by every budget pause.

        Returns:
            ``time.time()``. Controllers and executors share this clock so a pause
            started in one is visible to the other.
        """
        return time.time()

    @classmethod
    def check_minimum(cls, controller_id, amount: Decimal, price: Decimal, minimum_quote: Decimal):
        """Report whether an order meets the quote notional minimum.

        Args:
            controller_id: Controller placing the order. Used only to remember the skip.
            amount: Base size of the order.
            price: Order price.
            minimum_quote: Minimum ``abs(amount * price)``. ``0`` disables the check.

        Returns:
            ``(True, None)`` when the order is allowed.
            ``(False, reason)`` when the notional is below the minimum or is not a
            usable number while a minimum is set. A notional equal to the minimum
            is allowed.
        """
        try:
            notional = abs(Decimal(str(amount)) * Decimal(str(price)))
        except (InvalidOperation, TypeError, ValueError, ArithmeticError):
            notional = None
        if notional is not None and not notional.is_finite():
            notional = None
        if minimum_quote <= 0 or (notional is not None and notional >= minimum_quote):
            return True, None
        reason = (
            f"notional {notional} is below minimum {minimum_quote}"
            if notional is not None
            else f"notional is not a usable number for minimum {minimum_quote}"
        )
        cls._states.setdefault(controller_id, {})["last_skip_reason"] = reason
        return False, reason

    @classmethod
    def should_log(cls, controller_id, reason, now, interval=60):
        """Report whether a repeated skip reason should be logged again.

        Args:
            controller_id: Controller that produced ``reason``.
            reason: Skip text.
            now: Current timestamp in seconds.
            interval: Seconds to suppress the same reason. Defaults to 60.

        Returns:
            ``True`` when this reason has not been logged inside ``interval``.
        """
        state = cls._states.setdefault(controller_id, {})
        if state.get("last_log_reason") == reason and now - state.get("last_log_at", 0) < interval:
            return False
        state.update({"last_log_reason": reason, "last_log_at": now})
        return True

    @classmethod
    def snapshot(cls, controller_id, now, side=None):
        """Return the pause and last minimum-skip state for status output.

        Args:
            controller_id: Controller to describe.
            now: Current timestamp in seconds.
            side: Limit the pause to this side. ``None`` includes every side.

        Returns:
            A dict with ``no_budget_paused``, resume and pause times, the last
            error, the paused side name, and the last minimum-skip reason.
        """
        state = cls._states.get(controller_id, {})
        active = cls._pauses(state, now, side=side)
        all_pauses = cls._pauses(state, now, side=side, active_only=False)
        latest_active = max(active, key=lambda pause: pause["paused_at"]) if active else None
        latest = latest_active or (max(all_pauses, key=lambda pause: pause["paused_at"]) if all_pauses else None)
        return {
            "no_budget_paused": latest_active is not None,
            "no_budget_resume_at": latest_active.get("resume_at") if latest_active else None,
            "no_budget_paused_at": latest.get("paused_at") if latest else None,
            "no_budget_last_error": latest.get("last_error") if latest else state.get("last_error"),
            "no_budget_side": latest["side"].name if latest and latest.get("side") is not None else None,
            "min_order_last_skip_reason": state.get("last_skip_reason"),
        }
