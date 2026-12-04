"""Cover command service for Adaptive Cover Pro."""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Iterator
from time import monotonic
from typing import Any

from homeassistant.components.cover.const import DOMAIN as COVER_DOMAIN
from homeassistant.const import (
    STATE_CLOSED,
    STATE_OPEN,
    STATE_UNAVAILABLE,
)
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval

from ...const import (
    COMMAND_QUEUE_MAX_WAIT_SECONDS,
    COMMAND_QUEUE_PASS_BUDGET_FRACTION,
    DEFAULT_ENDPOINT_USE_OPEN_CLOSE,
    DEFAULT_TRANSIT_TIMEOUT_SECONDS,
    MAX_POSITION_RETRIES,
    POSITION_CHECK_INTERVAL_MINUTES,
    POSITION_CLOSED,
    POSITION_OPEN,
    POSITION_TOLERANCE_PERCENT,
)
from ...cover_types.base import (
    CAP_HAS_STOP,
    caps_get,
)
from ...diagnostics.event_buffer import EventBuffer
from ...helpers import (
    check_cover_features,
    get_last_updated,
    is_assumed_state,
)
from . import gates
from .diagnostics import DiagnosticsRecorder
from .position_context import PositionContextTracker
from .queue import CommandQueue, QueueGrant
from .routing import (
    ServiceCallPlan,
    build_limit_positions,
    build_special_positions,
    is_my_preset_target,
    route_service_call,
)
from .state_classifier import StateClassifier
from .state_store import (
    PerEntityState,
    PositionContext,
    TravelCalibration,
    TravelPlan,
    build_travel_plan,
)
from .stop import StopTracker

__all__ = [
    "CoverCommandService",
    "PerEntityState",
    "PositionContext",
    "ServiceCallPlan",
    "TravelCalibration",
    "TravelPlan",
    "build_limit_positions",
    "build_special_positions",
    "build_travel_plan",
    "is_my_preset_target",
    "route_service_call",
]

# Default for ``apply_position``'s ``dispatch_token``: "this caller minted no
# stamp — ask the policy". It cannot be ``None``, because ``None`` is itself a
# valid stamp meaning "no dispatch produced this number", which the day/night
# rail gate resolves to the install's own frame. A caller that HAS the
# provenance — the external-command interlock, whose targets came off a service
# call rather than out of ``resolve_entity_target`` — supplies it explicitly
# instead of letting ``capture_dispatch_token`` answer about an unrelated
# earlier dispatch (issue #1115, #1138).
_STAMP_FROM_POLICY: Any = object()


def _is_latchable_special(position: int, context: PositionContext) -> bool:
    """Return True if *position* takes the one-shot ``snapped_limit`` latch.

    Always-enforced min/max limits (issue #1350) plus every other mid-range
    special (default_height, sunset_pos, my_position). The 0/100 endpoints are
    excluded: they keep their own #629 bypass and the forced_endpoint latch.
    """
    return position in context.limit_positions or (
        POSITION_CLOSED < position < POSITION_OPEN
        and position in context.special_positions
    )


class CoverCommandService:
    """Self-contained service for positioning cover entities.

    Owns the full cover positioning lifecycle:
    - Gate checks (auto control, time window, delta, time, manual override)
    - Service call preparation and execution
    - Per-entity state via ``PerEntityState`` (target, waiting, retry_count, ...)
    - Reconciliation timer: every minute, re-sends target if cover missed it
    - Diagnostic tracking (last action, last skipped action)

    Usage:
        1. Call ``start()`` after HA is ready (first refresh).
        2. Call ``apply_position(entity_id, position, reason, context=ctx)``
           whenever the desired position changes.
        3. Call ``stop()`` on shutdown/unload.
        4. Call ``check_target_reached(entity_id, reported_position)`` from
           the coordinator's cover-state-change handler.

    """

    # Default capabilities for covers when entity not ready
    _DEFAULT_CAPABILITIES = {
        "has_set_position": True,
        "has_set_tilt_position": False,
        "has_open": True,
        "has_close": True,
    }

    def __init__(
        self,
        hass: HomeAssistant,
        logger,
        cover_type: str,
        grace_mgr,
        open_close_threshold: int = 50,
        check_interval_minutes: int = POSITION_CHECK_INTERVAL_MINUTES,
        position_tolerance: int = POSITION_TOLERANCE_PERCENT,
        max_retries: int = MAX_POSITION_RETRIES,
        transit_timeout_seconds: int = DEFAULT_TRANSIT_TIMEOUT_SECONDS,
        on_tick=None,
        endpoint_use_open_close: bool = DEFAULT_ENDPOINT_USE_OPEN_CLOSE,
        *,
        policy=None,
        event_buffer=None,
        debug_log=None,
        on_command_sent=None,
        get_travel_calibration=None,
        command_queue: CommandQueue | None = None,
    ) -> None:
        """Initialize the CoverCommandService.

        Args:
            hass: Home Assistant instance
            logger: Logger instance
            cover_type: Cover type string (cover_blind, cover_awning, cover_tilt)
            grace_mgr: GracePeriodManager instance
            open_close_threshold: Threshold (0-100) for open/close-only covers
            endpoint_use_open_close: When True (issue #697), a final target of
                100 fires cover.open_cover and 0 fires cover.close_cover on
                position-capable covers, instead of set_cover_position(100/0).
            check_interval_minutes: How often reconciliation runs (minutes)
            position_tolerance: Allowed deviation between target and actual (%)
            max_retries: Max reconciliation attempts per target before giving up
            transit_timeout_seconds: Seconds without forward progress before the
                wait_for_target backstop fires.  Defaults to DEFAULT_TRANSIT_TIMEOUT_SECONDS
                (45s).  Set higher for slow covers that take longer to complete a traverse.
            on_tick: Optional async callable(now) invoked at the start of each
                reconciliation tick. Use for coordinator-level periodic work
                (e.g. time window transition checks) that must run on the same
                interval without an extra timer.
            event_buffer: Shared diagnostic ring buffer (optional). When provided,
                cover_command_sent and cover_command_skipped events are appended.
            debug_log: Optional ``(category, msg, *args) -> None`` callable used
                by the manual-override classifier so its diagnostic lines respect
                the coordinator's debug-categories gate.  Defaults to plain
                ``logger.debug`` when omitted.
            on_command_sent: Optional ``(entity_id) -> None`` callable invoked
                whenever an outbound position command is dispatched (alongside
                the command grace period start).  The coordinator wires this to
                ``AdaptiveCoverManager.note_command_sent`` so time-based
                manual-override detectors can clock the post-command window.
            policy: The config entry's OWN ``CoverTypePolicy`` instance. Pass it
                whenever one exists (the coordinator does) so this manager and
                the dispatch path share one object: a policy that carries
                per-cycle state — the Model C day/night rail roles behind
                ``order_for_dispatch`` / ``await_dispatch_clearance`` — answers
                from a private instance nobody primes, and every question this
                manager asks it silently degrades to the default (issue #1115).
                Omitted, a fresh instance is built from ``cover_type``, which is
                still correct for the stateless axis/capability queries.
            get_travel_calibration: Optional ``(entity_id) -> Mapping | None``
                returning that entity's row from the ``travel_time_calibration``
                option table, used to build a ``TravelPlan`` for each dispatched
                move. A live callable rather than a cached copy: the table is
                rewritten out-of-band by the calibrator and by the options flow's
                manual-entry step, so a snapshot taken at construction (or once
                per cycle) would serve stale numbers until the next reload.
                Omitted, no travel plans are recorded and every estimated-position
                surface stays empty — the pre-calibration behaviour.
            command_queue: The shared :class:`CommandQueue` this entry's cover
                was assigned to, or ``None`` for the overwhelmingly common
                unqueued cover (issue #1189). Shared ACROSS config entries —
                the whole point is that independent instances driving the same
                one-way radio take turns — so it is looked up in the registry
                and refcounted by the coordinator, never owned here. ``None``
                keeps the dispatch path byte-identical to the behaviour before
                the queue existed: no await, no allocation, no registry touch.

        """
        # Local import: ``cover_types.venetian.sequencer`` imports
        # ``managers.cover_command.gates`` (a sibling module) for the tilt
        # min-delta check, so a module-level ``from ...cover_types import
        # get_policy`` here can still close a partial-init loop on first
        # load. The policy is only consulted at construction time and
        # afterwards through ``self._policy``, so the local import is cheap.
        from ...cover_types import get_policy

        self._hass = hass
        self._logger = logger
        self._cover_type = cover_type
        # Resolve once at construction time so internal call sites read
        # ``self._policy`` instead of comparing ``cover_type`` strings. The
        # policy carries the axis descriptors that control which HA service
        # this manager calls — see ``_prepare_service_call`` and
        # ``_read_position_with_capabilities``.
        self._policy = policy if policy is not None else get_policy(cover_type)
        self._grace_mgr = grace_mgr
        self._open_close_threshold = open_close_threshold
        self._endpoint_use_open_close = endpoint_use_open_close
        self._check_interval_minutes = check_interval_minutes
        self._position_tolerance = position_tolerance
        self._max_retries = max_retries
        self._wait_for_target_timeout_seconds = transit_timeout_seconds
        self._on_tick = on_tick
        self._on_command_sent = on_command_sent
        self._get_travel_calibration = get_travel_calibration
        # Cross-entry dispatch queue (issue #1189). Set before the StopTracker
        # below, which reads it through a live lambda so an ACP-issued stop can
        # tell the queue the air is busy without taking a turn in it.
        self._queue: CommandQueue | None = command_queue

        # True while a travel-time calibration run owns the covers. Blocks every
        # outbound command from ``apply_position`` and stands the reconciliation
        # pass down, so automation cannot fight a run that is deliberately
        # driving covers to their mechanical stops. Deliberately absolute — it
        # outranks is_safety and force, because a safety command colliding with
        # a rail mid-sweep is worse than a safety command deferred by the couple
        # of minutes a run lasts. The escape hatch is the panic stop service,
        # which cancels the run outright rather than racing it.
        self._calibrating: bool = False

        # Per-entity positioning state — single source of truth.
        # All previously-parallel dicts/sets (target_call, _sent_at,
        # wait_for_target, _last_progress_at, _retry_counts, _gave_up,
        # _safety_targets, _last_reconcile_time) live as fields on
        # PerEntityState. External callers go through the typed accessors
        # (get_target/set_target/is_waiting_for_target/...) or via state()
        # for white-box / test access.
        self._state: dict[str, PerEntityState] = {}

        # Stop tracker owns the ACP-originated cover.stop_cover deque plus the
        # try_stop_one orchestration. The EVENT_CALL_SERVICE listener in the
        # coordinator uses ``was_acp_stop_context`` to distinguish our own stop
        # commands from user-initiated stops.
        self._stop_tracker = StopTracker(
            hass,
            logger,
            dry_run_fn=lambda: self._dry_run,
            is_in_transit_fn=self.is_cover_in_transit,
            queue_fn=lambda: self._queue,
        )

        # Position-context tracker mirrors the stop tracker for the
        # set_cover_position / open_cover / close_cover service calls. The
        # coordinator's state-change handler uses ``was_acp_position_context``
        # to fast-path user-initiated state changes into manual override
        # detection (assumed-state and OPEN/CLOSE-only covers can't be detected
        # via position math alone — see #manual-override-assumed-state fix).
        self._position_context_tracker = PositionContextTracker()

        # Entities currently under manual override — reconciliation skips these
        # so it doesn't fight the user by resending the old integration target.
        # Updated by the coordinator after every manual override state change.
        # Safety handlers (force override, weather) overwrite target_call via
        # apply_position(is_safety=True) so they always take effect regardless.
        self._manual_override_entities: set[str] = set()

        # Whether automatic control is currently enabled.  Synced by the
        # coordinator each update cycle (alongside manual_override_entities).
        # Reconciliation skips non-safety targets when this is False so it
        # doesn't fight the user's intention to pause automation.
        self._auto_control_enabled: bool = True

        # Whether the coordinator's operational time window is currently active.
        # Synced by the coordinator each update cycle (alongside auto_control_enabled).
        # Reconciliation skips non-safety targets when this is False so stale
        # daytime targets are not resent overnight.
        self._in_time_window: bool = True

        # Master kill switch — when False, ALL outbound cover commands are blocked,
        # including safety handlers (force override, weather) and reconciliation.
        # Synced by the coordinator each update cycle from the Integration Enabled switch.
        self._enabled: bool = True

        # When True, the reconciliation pass resends on a position mismatch until
        # the cover reaches the target. When False (the default), the cover is
        # commanded once and left where it lands; a settled landing-delta then
        # surfaces as a manual override instead of a retry (issue #591). Synced by
        # the coordinator each update cycle.
        self._enable_position_matching: bool = False

        # Dry-run mode — when True, no outbound cover commands are sent, but the
        # full update cycle (pipeline, diagnostics, sensors) runs normally.
        # Synced by the coordinator each update cycle from the Debug & Diagnostics option.
        self._dry_run: bool = False

        # Diagnostic recorder owns last_cover_action / last_skipped_action
        # snapshots and pushes cover_command_sent / cover_command_skipped
        # events into the shared event buffer.
        self._event_buffer: EventBuffer | None = event_buffer
        self._diag = DiagnosticsRecorder(event_buffer=event_buffer)

        # Manual-override state classifier — the per-event "is this our own
        # transit or a user move" decision (issues #147, #172, #186, #271,
        # #285).  Body was extracted verbatim from the coordinator in Phase F.
        # ``debug_log`` defaults to a plain logger.debug; the coordinator
        # passes its own _debug_log so debug_mode + debug_categories still
        # gate INFO-level emission.
        if debug_log is None:

            def debug_log(_category, msg, *args):
                logger.debug(msg, *args)

        self._state_classifier = StateClassifier(
            self,
            event_buffer=event_buffer,
            debug_log=debug_log,
        )

        # Reconciliation timer handle (async_track_time_interval unsubscribe fn)
        self._reconcile_unsub = None

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    def start(self) -> None:
        """Start the internal reconciliation timer.

        Call once after first refresh. Safe to call multiple times (no-op if
        already running).

        """
        if self._reconcile_unsub is not None:
            return  # Already started

        interval = dt.timedelta(minutes=self._check_interval_minutes)
        self._reconcile_unsub = async_track_time_interval(
            self._hass,
            self.run_reconciliation_pass,
            interval,
        )
        self._logger.debug(
            "CoverCommandService: reconciliation timer started (interval: %s)", interval
        )

    def stop(self) -> None:
        """Stop the internal reconciliation timer.

        Call on integration unload / coordinator shutdown.

        """
        if self._reconcile_unsub is not None:
            self._reconcile_unsub()
            self._reconcile_unsub = None
            self._logger.debug("CoverCommandService: reconciliation timer stopped")

    # ------------------------------------------------------------------ #
    # Per-entity state — typed accessors over PerEntityState.
    # The single backing store is ``self._state: dict[str, PerEntityState]``.
    # Every read or write — internal, external, or test — goes through the
    # methods below. There is no dict-shaped facade and no parallel state.
    # White-box tests that need to set seldom-touched fields use ``state()``
    # to obtain the live record and assign fields directly.
    # ------------------------------------------------------------------ #

    def state(self, entity_id: str) -> PerEntityState:
        """Return the live per-entity record, creating one if it does not exist.

        Mutations to the returned record are persisted in the service's
        backing dict. Use this for white-box / test access; production code
        should prefer the typed methods (``get_target``, ``set_waiting``,
        etc.) when available.
        """
        s = self._state.get(entity_id)
        if s is None:
            s = PerEntityState()
            self._state[entity_id] = s
        return s

    def _get(self, entity_id: str) -> PerEntityState:
        """Return the existing record, or a fresh empty one (does NOT insert).

        For read-only callers that should not pollute ``_state`` with empty
        records. The returned object is a transient when missing — mutations
        won't persist.
        """
        return self._state.get(entity_id) or PerEntityState()

    def has_target(self, entity_id: str) -> bool:
        """Return True if a target is currently recorded for ``entity_id``."""
        s = self._state.get(entity_id)
        return s is not None and s.target is not None

    def get_target(self, entity_id: str) -> int | None:
        """Return the most recently commanded target position, or None if unset."""
        s = self._state.get(entity_id)
        return None if s is None else s.target

    def get_position_at_send(self, entity_id: str) -> int | None:
        """Return the raw axis value read at the moment the target was dispatched.

        ``None`` when no command has been dispatched for this entity (or its
        target was rehydrated by :meth:`restore_target` rather than
        commanded). See ``PerEntityState.position_at_send`` for the full
        contract. The classifier's sole read path for this field (issue
        #1139) — it never reaches into ``_state`` directly.
        """
        s = self._state.get(entity_id)
        return None if s is None else s.position_at_send

    def set_target(
        self,
        entity_id: str,
        position: int | None,
        *,
        dispatch_token: Any = None,
    ) -> None:
        """Set the commanded target position. ``None`` clears the target.

        The ONE writer of the ``(target, dispatch_token)`` pair (issue #1115).
        ``dispatch_token`` is the cover-type policy's opaque stamp for the
        dispatch that produced ``position`` — see ``PerEntityState`` — and it is
        written here, beside the target, precisely so no code path can record
        one without the other. Callers with no dispatch behind the write (a
        rehydrated target, an externally-observed My move, a clear) leave it at
        ``None``: no provenance is the honest answer there.
        """
        s = self.state(entity_id)
        s.target = position
        s.dispatch_token = dispatch_token

    def restore_target(self, entity_id: str, target: int | None) -> bool:
        """Rehydrate a persisted command target after an ACP reload (issue #1022).

        The command-target store is rebuilt empty on every setup, so after a
        reload ``get_target`` returns ``None`` and the coordinator computes
        ``has_recorded_target=False``. A context-less remote move on a cover that
        is resting on its last commanded position is then forced through the
        guard-less no-target rescue branch instead of the fully-guarded normal
        detection path. Seeding the persisted target back in restores
        ``has_recorded_target=True``.

        Guards, mirroring the #1019/#1021 restore discipline:
        - never clobber a target already set live this session;
        - only accept an int-able target within 0–100;
        - only seed when the cover is STILL resting on that target (within the
          existing tolerance SSOT, :meth:`_at_target`), so reconciliation issues
          no command on setup (guards #187);
        - route through the :meth:`set_target` chokepoint — no parallel write;
        - never tag a safety target and never dispatch a command.

        Returns True only when a target was restored.
        """
        if self.has_target(entity_id):
            return False  # never clobber a live command target
        try:
            target_int = int(target)
        except (TypeError, ValueError):
            return False
        if not 0 <= target_int <= 100:
            return False
        actual = self._get_current_position(entity_id)
        if actual is None or not self._at_target(actual, target_int):
            return False
        self.set_target(entity_id, target_int)
        self._logger.debug(
            "CoverCommandService: restored command target %s%% for %s "
            "(resting at %s%%) after reload",
            target_int,
            entity_id,
            actual,
        )
        return True

    def iter_targets(self) -> Iterator[tuple[str, int]]:
        """Yield (entity_id, target) for every entity with a recorded target."""
        for eid, s in list(self._state.items()):
            if s.target is not None:
                yield eid, s.target

    def is_entity_unavailable(self, entity_id: str) -> bool:
        """Return True when HA has no usable state for ``entity_id``.

        The single statement of "this cover cannot be commanded right now",
        shared by ``apply_position``'s own ``cover_unavailable`` gate and by
        every caller that needs to know the same thing BEFORE dispatching — the
        coupled-cover interlock has to, because its correction moves a second
        entity and must not spend that move on a command the gate below will
        refuse anyway. Two copies of this predicate is how one of them ends up
        checking ``unknown`` and the other not.
        """
        state_obj = self._hass.states.get(entity_id)
        return state_obj is None or state_obj.state == STATE_UNAVAILABLE

    def is_waiting_for_target(self, entity_id: str) -> bool:
        """Return True if the cover is currently expected to be moving toward target."""
        s = self._state.get(entity_id)
        return bool(s and s.waiting)

    def set_waiting(self, entity_id: str, value: bool) -> None:
        """Mark an entity as waiting (or no-longer-waiting) for its target.

        Clearing ``waiting`` also drops the synthetic transit direction so the
        opening/closing indicator disappears the moment the transit window
        closes (the ``transit_states()`` surface is gated on ``waiting``).
        """
        s = self.state(entity_id)
        if value:
            s.waiting = True
        else:
            self._clear_waiting(s)

    def _clear_waiting(self, s: PerEntityState) -> None:
        """Clear the waiting flag and every transit-scoped display value with it.

        Single funnel for every "no longer in transit" site so the
        opening/closing indicator (``transit_direction``) and the position ramp
        (``travel_plan``) never outlive the ``waiting`` window both are gated on.
        A plan left behind here would keep a settled cover animating, and — via
        ``has_travel_plans`` — keep the proxy cover's 1 s tick alive forever.
        """
        s.waiting = False
        s.transit_direction = None
        s.travel_plan = None

    def waiting_entities(self) -> list[str]:
        """Return all entities currently in ``waiting=True``."""
        return [eid for eid, s in self._state.items() if s.waiting]

    def is_safety_target(self, entity_id: str) -> bool:
        """Return True if this entity's current target was set via a safety override."""
        s = self._state.get(entity_id)
        return bool(s and s.is_safety)

    def _revoke_safety_verdict(self, entity_id: str) -> None:
        """Take one row's safety licence away. Unconditional, by design.

        The single revoke, shared by every site that has one:

        * the three ``apply_position`` hysteresis gates, via
          ``_record_safety_verdict`` (which owns the asymmetry argument — this
          helper owns only the write);
        * ``revoke_safety_verdicts`` below, for the Integration-Enabled kill
          switch / ``emergency_stop`` and for the coordinator's closed-clock
          non-admitted cycle (#1311).

        Never gated — not on the booked target, not on the flag's current
        value. Withholding a revoke IS #1165; the failure is argued in full on
        ``_record_safety_verdict``. ``target`` is deliberately untouched: a
        revoke takes a licence away, it does not un-book a number (#1311
        decision (a)).
        """
        self.state(entity_id).is_safety = False

    def revoke_safety_verdicts(self) -> None:
        """Revoke the safety licence on every tracked row; leave every target.

        Two callers, one rule, both of which establish instance-wide that no
        safety verdict is live before calling:

        * the Integration-Enabled kill switch and ``emergency_stop``, paired
          with ``clear_non_safety_targets()``;
        * ``coordinator.async_handle_state_change``'s closed-clock branch, on
          the cycle that admits nothing (#1311). The gate lives at that call
          site — ``not _pipeline_acts_outside_clock_window`` — and works
          because the pipeline result is per-instance, so a single live safety
          verdict anywhere would have kept the branch from firing.
        """
        for entity_id in list(self._state):
            self._revoke_safety_verdict(entity_id)

    def revoke_safety_verdict(self, entity_id: str) -> None:
        """Revoke one entity's safety licence for a booking no safety decision made.

        Public sibling of :meth:`_revoke_safety_verdict`, for callers outside
        this module — the coordinator, specifically — that need to invalidate
        a single row's licence without reaching across the module boundary
        into the private funnel. Same unconditional contract: not gated on
        the booked target, not on the flag's current value.

        Motivating caller: ``coordinator.async_check_cover_service_call``'s
        external ``stop_cover`` handling (#1225). An external stop is a user
        action, not a safety decision, so the My target it books is a pure
        revoke — never a grant, mirroring the asymmetry
        ``_record_safety_verdict`` already establishes for the
        pipeline-routed dispatch path (revoke unconditionally, grant only
        against that cycle's own ``routed_target``).
        """
        self._revoke_safety_verdict(entity_id)

    # ------------------------------------------------------------------ #
    # Assumed display position (issue #888) — display-only fallback for
    # open/close-only covers with no native position feedback.
    # ------------------------------------------------------------------ #

    def get_assumed_position(self, entity_id: str) -> int | None:
        """Return the assumed display position for ``entity_id``, or None.

        Display-only (issue #888): the reported-position surfaces
        (``CoverProvider.read_positions``) fall back to this ONLY when the live
        HA read is None. NEVER consulted by the command-dispatch read path
        (``_read_position_with_capabilities`` / ``get_current_position``) — see
        §3b — so the delta / same-position / endpoint gates stay raw.
        """
        s = self._state.get(entity_id)
        return None if s is None else s.assumed_position

    def record_assumed_position(self, entity_id: str, value: int) -> None:
        """Store an assumed display position for ``entity_id``."""
        self.state(entity_id).assumed_position = value

    def clear_assumed_position(self, entity_id: str) -> None:
        """Drop any stored assumed display position for ``entity_id``."""
        s = self._state.get(entity_id)
        if s is not None:
            s.assumed_position = None

    def _record_assumed_if_blind(
        self, entity_id: str, routed_target: int | None, caps: Any | None = None
    ) -> None:
        """Record (or clear) the assumed display position after ACP drives a cover.

        Single shared write for both My paths (``send_my_position`` and the
        command-sent tail of ``apply_position``) and the coordinator's external
        stop→My path. Gated on ``not policy.position_axis_supported(caps)`` so
        the assumed value is confined to open/close-only covers that report no
        native position:

        - open/close-only cover → stash ``routed_target`` as the assumed value
          (the routed My target, or the routed open/close endpoint).
        - position-capable cover → clear any stale assumed value so a real read
          can never be masked (dedupes the clear-on-native-command path).

        Never touches the command-dispatch read path (§3b); recording happens
        only after the command has already dispatched, so this cycle's gates —
        which read raw HA state — are unaffected.
        """
        if caps is None:
            caps = self.get_cover_capabilities(entity_id)
        if self._policy.position_axis_supported(caps):
            self.clear_assumed_position(entity_id)
            return
        if routed_target is not None:
            self.record_assumed_position(entity_id, routed_target)

    # ------------------------------------------------------------------ #
    # Transit direction (opening/closing indicator) — display-only, for
    # no-feedback open/close-only covers that report no position and no
    # opening/closing state. Surfaced only during the transit-timeout window
    # (gated on ``waiting``) so the companion card can show motion.
    # ------------------------------------------------------------------ #

    def get_transit_direction(self, entity_id: str) -> str | None:
        """Return the synthetic travel direction for ``entity_id``, or None.

        ``"opening"`` / ``"closing"`` while ACP believes an open/close-only
        cover is mid-transit; ``None`` otherwise.
        """
        s = self._state.get(entity_id)
        return None if s is None else s.transit_direction

    def clear_transit_direction(self, entity_id: str) -> None:
        """Drop any stored synthetic travel direction for ``entity_id``."""
        s = self._state.get(entity_id)
        if s is not None:
            s.transit_direction = None

    def transit_states(self) -> dict[str, str]:
        """Return ``{entity_id: direction}`` for every cover mid-transit.

        Gated on ``waiting`` so an entry clears exactly when the transit-timeout
        window closes — a direction recorded on a settled cover is not surfaced.
        """
        return {
            eid: s.transit_direction
            for eid, s in self._state.items()
            if s.waiting and s.transit_direction
        }

    def _set_transit_direction_if_blind(
        self,
        entity_id: str,
        routed_target: int | None,
        prior_position: int | None,
        caps: Any | None = None,
    ) -> None:
        """Record (or clear) the synthetic travel direction after ACP drives a cover.

        Confined to open/close-only covers (no native position axis): a
        position-reporting cover animates via % and never gets a synthetic
        direction, so its stale value is cleared. The direction falls out of a
        raw target-vs-prior comparison in the same non-inverted display frame as
        ``cover_positions`` (100=open, 0=closed) — higher target than prior is
        "opening". Inverse state is NOT applied here.
        """
        if caps is None:
            caps = self.get_cover_capabilities(entity_id)
        if self._policy.position_axis_supported(caps):
            self.clear_transit_direction(entity_id)
            return
        if routed_target is None or prior_position is None:
            self.clear_transit_direction(entity_id)
            return
        if routed_target > prior_position:
            self.state(entity_id).transit_direction = "opening"
        elif routed_target < prior_position:
            self.state(entity_id).transit_direction = "closing"
        else:
            self.clear_transit_direction(entity_id)

    # ------------------------------------------------------------------ #
    # Travel plans — the position-vs-time model for an in-flight move.
    # Same lifecycle as transit_direction above (written at the dispatch
    # chokepoint, cleared by _clear_waiting, surfaced only while ``waiting``),
    # but where that says only WHICH WAY a cover is going, this says where it
    # should appear to be. Requires a travel-time calibration; absent one every
    # surface here is empty and nothing changes.
    # ------------------------------------------------------------------ #

    def _record_travel_plan(
        self,
        entity_id: str,
        *,
        routed_target: int | None,
        from_position: int | None,
        started_at: dt.datetime,
        caps: dict[str, bool] | None,
    ) -> None:
        """Model this dispatch as a ramp, or clear any stale one.

        Always writes: a cover that loses its calibration, or moves to where it
        already is, must not keep animating along the previous move's plan.
        """
        s = self.state(entity_id)
        if self._get_travel_calibration is None:
            s.travel_plan = None
            return
        axis = self._policy.select_default_axis(caps or {})
        s.travel_plan = build_travel_plan(
            self._get_travel_calibration(entity_id),
            from_position=from_position,
            to_position=routed_target,
            started_at=started_at,
            span=axis.value_max - axis.value_min,
        )

    def get_travel_plan(self, entity_id: str) -> TravelPlan | None:
        """Return the in-flight ramp for ``entity_id``, or None.

        Gated on ``waiting`` for the same reason ``transit_states`` is: a plan
        recorded on a cover that has since settled describes a move that is over.
        """
        s = self._state.get(entity_id)
        if s is None or not s.waiting:
            return None
        return s.travel_plan

    def travel_plans(self) -> dict[str, dict[str, Any]]:
        """Return ``{entity_id: payload}`` for every cover mid-ramp.

        The companion card's contract — see ``TravelPlan.as_payload``.
        """
        return {
            eid: s.travel_plan.as_payload()
            for eid, s in self._state.items()
            if s.waiting and s.travel_plan is not None
        }

    def has_travel_plans(self) -> bool:
        """Whether any cover is mid-ramp right now.

        Drives the proxy cover's republish timer (``cover.py``), which exists
        only while this is True — hence a dedicated predicate rather than
        ``bool(self.travel_plans())``, which would build and throw away a dict
        of payloads once a second.
        """
        return any(
            s.waiting and s.travel_plan is not None for s in self._state.values()
        )

    def estimated_position(
        self, entity_id: str, now: dt.datetime | None = None
    ) -> int | None:
        """Modelled position of ``entity_id`` right now, or None if not moving.

        DISPLAY ONLY. Never consulted by a command gate and never merged into
        the position read the gates use (§3b): it is derived from a clock, not
        from the cover, and putting it in front of the delta gates would let a
        model decide whether to send a command.
        """
        plan = self.get_travel_plan(entity_id)
        if plan is None:
            return None
        return plan.position_at(now or dt.datetime.now(dt.UTC))

    def estimated_positions(self, now: dt.datetime | None = None) -> dict[str, int]:
        """Return ``{entity_id: modelled position}`` for every cover mid-ramp."""
        stamp = now or dt.datetime.now(dt.UTC)
        return {
            eid: s.travel_plan.position_at(stamp)
            for eid, s in self._state.items()
            if s.waiting and s.travel_plan is not None
        }

    def begin_transit(self, entity_id: str, direction: str | None) -> None:
        """Open a transit-timeout window with a pre-computed direction.

        Used by the coordinator's user-stop→My path: the My move never flows
        through ``_prepare_service_call`` (it's a bare ``stop_cover``), so this
        marks the entity ``waiting`` and stamps ``sent_at`` + ``transit_direction``
        so the ~45s reconciliation timer runs and the card shows motion.
        """
        s = self.state(entity_id)
        s.waiting = True
        s.sent_at = dt.datetime.now(dt.UTC)
        s.transit_direction = direction

    # ------------------------------------------------------------------ #
    # Properties
    # ------------------------------------------------------------------ #

    @property
    def is_tilt_cover(self) -> bool:
        """Whether this cover's primary axis is the tilt axis.

        Kept as a thin wrapper over the policy so existing tests / callers that
        introspect this property keep working. New code should reach for the
        cover-type policy (``self._policy.select_default_axis(caps)``) directly
        because the answer to "use the tilt service?" depends on the entity's
        capabilities, not just on the configured cover type.
        """
        from ...cover_types.base import AXIS_NAME_TILT

        return self._policy.axes[0].name == AXIS_NAME_TILT

    @property
    def manual_override_entities(self) -> set[str]:
        """Return the set of entities currently under manual override."""
        return self._manual_override_entities

    @manual_override_entities.setter
    def manual_override_entities(self, entities: set[str]) -> None:
        """Update the set of entities under manual override.

        Called by the coordinator after each update cycle so reconciliation
        knows which entities to skip.  Safety handlers (force override,
        weather) overwrite target_call via apply_position(is_safety=True) so
        they always take effect regardless of this set.
        """
        self._manual_override_entities = set(entities)

    @property
    def auto_control_enabled(self) -> bool:
        """Whether automatic control is currently enabled."""
        return self._auto_control_enabled

    @auto_control_enabled.setter
    def auto_control_enabled(self, value: bool) -> None:
        """Update the automatic control flag.

        Called by the coordinator each update cycle so reconciliation knows
        whether to resend non-safety targets.  When False, only targets that
        were sent via apply_position(is_safety=True) — i.e. safety overrides —
        are eligible for reconciliation resends.
        """
        self._auto_control_enabled = value

    @property
    def in_time_window(self) -> bool:
        """Whether the coordinator's operational time window is currently active."""
        return self._in_time_window

    @in_time_window.setter
    def in_time_window(self, value: bool) -> None:
        """Update the time window flag.

        Called by the coordinator each update cycle so reconciliation knows
        whether to resend non-safety targets.  When False, only safety targets
        (sent via apply_position(is_safety=True)) are eligible for reconciliation.
        """
        self._in_time_window = value

    @property
    def enabled(self) -> bool:
        """Whether the integration is enabled (master kill switch)."""
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        """Update the integration enabled flag.

        When False, ALL outbound cover commands are blocked — including safety
        handlers (force override, weather) and reconciliation.  Synced by the
        coordinator each update cycle from the Integration Enabled switch.
        """
        self._enabled = value

    @property
    def calibrating(self) -> bool:
        """Whether a travel-time calibration run currently owns the covers."""
        return self._calibrating

    @calibrating.setter
    def calibrating(self, value: bool) -> None:
        """Hand the covers to (or back from) a calibration run.

        Set by ``TravelTimeCalibrator`` around a run, and cleared in a ``finally``
        so neither an exception nor a cancellation can leave automation switched
        off with no visible cause.
        """
        self._calibrating = bool(value)

    @property
    def enable_position_matching(self) -> bool:
        """Whether the reconciliation pass resends until the cover arrives (#591)."""
        return self._enable_position_matching

    @enable_position_matching.setter
    def enable_position_matching(self, value: bool) -> None:
        """Update the enable-position-matching flag.

        When False (the default), the reconciliation pass never resends on a
        mismatch — the cover is commanded once and left where it lands.  When
        True, the pass resends until the cover reaches the target.  Synced by
        the coordinator each update cycle from the runtime config.
        """
        self._enable_position_matching = value

    @property
    def dry_run(self) -> bool:
        """Whether dry-run mode is active (no cover commands sent)."""
        return self._dry_run

    @dry_run.setter
    def dry_run(self, value: bool) -> None:
        """Update the dry-run flag.

        When True, the full update cycle runs normally (pipeline, diagnostics,
        sensors) but no outbound cover commands are sent.  Synced by the
        coordinator each update cycle from the Debug & Diagnostics option.
        """
        self._dry_run = value

    @property
    def transit_timeout_seconds(self) -> int:
        """Configured transit-timeout used by manual-override transit backstop."""
        return self._wait_for_target_timeout_seconds

    @property
    def last_cover_action(self) -> dict[str, Any]:
        """Snapshot of the most recent cover command sent (for diagnostics)."""
        return self._diag.last_cover_action

    @property
    def last_skipped_action(self) -> dict[str, Any]:
        """Snapshot of the most recent skipped cover action (for diagnostics)."""
        return self._diag.last_skipped_action

    def get_entity_state_snapshot(self, entity_id: str) -> dict:
        """Return a diagnostic snapshot of per-entity positioning state."""
        s = self._get(entity_id)
        return {
            "target_call": s.target,
            "wait_for_target": s.waiting,
            "retry_count": s.retry_count,
            "gave_up": s.gave_up,
            "last_command_sent_at": s.sent_at.isoformat() if s.sent_at else None,
            "in_manual_override_set": entity_id in self._manual_override_entities,
            "safety_target": s.is_safety,
            # The narrower outside-window licence (issue #943 item B), beside
            # the safety verdict rather than folded into it — a diagnostics
            # reader has to be able to tell which one authorised a resend.
            "outside_window_constraint": s.outside_window_constraint,
            "last_reconcile_time": (
                s.last_reconcile_at.isoformat() if s.last_reconcile_at else None
            ),
        }

    def get_all_entity_state_snapshots(self) -> dict[str, dict]:
        """Return diagnostic snapshots for all tracked entities."""
        return {eid: self.get_entity_state_snapshot(eid) for eid in sorted(self._state)}

    def clear_non_safety_targets(self) -> None:
        """Remove non-safety target_call entries so stale targets cannot be resent.

        Called by the coordinator when the time window transitions from
        active to inactive.  Safety targets (force override, weather) are
        preserved so reconciliation can still drive covers to their safe
        position.
        """
        stale = [
            eid
            for eid, s in self._state.items()
            if s.target is not None and not s.is_safety
        ]
        for eid in stale:
            self.set_target(eid, None)
            s = self._state[eid]
            self._clear_waiting(s)
            s.retry_count = 0
            s.gave_up = False
        if stale:
            self._logger.debug(
                "Cleared %d stale non-safety target(s) on window close: %s",
                len(stale),
                stale,
            )

    def clear_outside_window_targets(self) -> None:
        """Revoke the outside-window licence, and the number it licensed.

        Called by the coordinator on the one path that proves the licence is
        spent: an update cycle OUTSIDE the user's clock window that admitted
        nothing (the slot released, or the cover already satisfies the bound).
        The target and its licence die together — a booked number nobody is
        allowed to resend is a trap waiting for the next code change to spring,
        and the licence is the only thing that let it be booked out here at all.

        Safety rows are spared entirely, target and flag alike: they answer to
        ``clear_non_safety_targets`` and to ``is_safety``'s own one-writer
        lifetime (#1226/#1165), which this sweeper must never reach into. That
        separation is the whole reason the two flags are separate fields.

        That contract is unchanged by #1311, but the rows it now sees are: the
        coordinator calls ``revoke_safety_verdicts()`` immediately before this,
        so a row that crossed the closing edge holding both licences arrives
        here already de-safetied and is swept. Sparing it is still correct —
        it is simply no longer a safety row by the time this runs.

        The constraint self-heals if it starts binding again: the next cycle
        that finds the cover in violation admits afresh and books a new target.
        """
        stale = [
            eid
            for eid, s in self._state.items()
            if s.outside_window_constraint and not s.is_safety
        ]
        for eid in stale:
            self.set_target(eid, None)
            s = self._state[eid]
            s.outside_window_constraint = False
            self._clear_waiting(s)
            s.retry_count = 0
            s.gave_up = False
        if stale:
            self._logger.debug(
                "Revoked %d outside-window constraint target(s): %s",
                len(stale),
                stale,
            )

    def discard_target(self, entity_id: str) -> None:
        """Remove all tracking state for an entity, including safety targets.

        Called on both manual-override edges — start (``on_engaged``) and
        clear (``on_cleared``, via :meth:`discard_targets`) — so that no
        integration target (including safety-tagged end-time defaults) can be
        resurrected by reconciliation while, or after, the user is controlling
        the cover.

        Clearing on the *cleared* edge matters because the override's own
        command target outlives it otherwise (issue #1052): when the
        post-cancel cycle recomputes a position the delta gates suppress —
        the cover is already within ``min_change`` of it — nothing overwrites
        ``target``, and the next reconcile tick drives the cover back to the
        cancelled override's position.

        Args:
            entity_id: Cover entity ID to clear.

        """
        existing = self._state.pop(entity_id, None)
        if existing is not None and existing.target is not None:
            self._logger.debug(
                "Discarded stale target for %s on manual override edge",
                entity_id,
            )

    def discard_targets(self, entity_ids: Iterable[str]) -> None:
        """Discard targets for several entities — the ``on_cleared`` edge shape.

        ``ManualOverrideManager`` fires ``on_cleared`` with a list, so this is
        the plural adapter over :meth:`discard_target` that the coordinator
        subscribes to. Entities with no tracked state are a no-op.

        Args:
            entity_ids: Cover entity IDs whose override just cleared.

        """
        for entity_id in entity_ids:
            self.discard_target(entity_id)

    # ------------------------------------------------------------------ #
    # Progress-aware transit tracking
    # ------------------------------------------------------------------ #

    def record_progress(self, entity_id: str, now: dt.datetime) -> None:
        """Record that the cover made forward progress toward its target at `now`.

        Called by the coordinator whenever a state-change event shows the cover
        moving closer to the commanded target (new_distance < old_distance).
        Resets the transit-timeout clock so slow-but-moving covers are not
        prematurely cleared by the backstop.
        """
        self.state(entity_id).last_progress_at = now

    def _transit_elapsed_without_progress(
        self, entity_id: str, now: dt.datetime
    ) -> float | None:
        """Seconds since the cover last made forward progress (or since sent_at).

        Returns the elapsed time the transit backstop should compare against the
        configured timeout. Uses ``last_progress_at`` as the reference when
        forward progress has been recorded; falls back to ``sent_at`` when no
        progress has been observed yet (covers that don't report intermediate
        positions, or the very first position event).

        Returns None if no sent_at is recorded for this entity (no command sent).
        """
        s = self._get(entity_id)
        reference = s.last_progress_at or s.sent_at
        if reference is None:
            return None
        return (now - reference).total_seconds()

    def transit_elapsed_without_progress(
        self, entity_id: str, now: dt.datetime
    ) -> float | None:
        """Public surface for the transit backstop's elapsed-since-progress reading.

        Delegates to :meth:`_transit_elapsed_without_progress` so existing tests
        that mock the private name keep working until the cover_command split
        replaces them in commit 4.
        """
        return self._transit_elapsed_without_progress(entity_id, now)

    async def apply_user_stop(self, entity_id: str) -> tuple[str, str]:
        """Send an ACP-context-stamped ``cover.stop_cover`` for a user-initiated stop.

        Routes through ``_stop_tracker.call_stop_cover`` so the resulting
        EVENT_CALL_SERVICE is recognised as ACP-originated and ignored by
        the coordinator's service-call listener.
        """
        await self._stop_tracker.call_stop_cover(entity_id)
        return "sent", "stop_cover"

    def was_acp_stop_context(self, context_id: str) -> bool:
        """Whether ``context_id`` belongs to an ACP-originated cover.stop_cover call.

        The coordinator's EVENT_CALL_SERVICE listener uses this predicate to
        skip stop_cover events that ACP itself triggered (so they don't get
        misread as user-initiated manual overrides).
        """
        return self._stop_tracker.was_acp_stop_context(context_id)

    def acp_stop_context_count(self, *, unique: bool = False) -> int:
        """Return the number of recorded ACP-originated stop_cover context ids.

        With ``unique=True`` returns the count of distinct ids, which lets
        callers verify production code minted a fresh context per stop call
        without inspecting the underlying deque.
        """
        return self._stop_tracker.acp_stop_context_count(unique=unique)

    def was_acp_position_context(self, context_id: str) -> bool:
        """Whether ``context_id`` belongs to an ACP-originated position-command call.

        Covers ``cover.set_cover_position`` / ``cover.open_cover`` /
        ``cover.close_cover`` issued by ``apply_position`` or reconciliation.
        The coordinator's state-change handler uses this predicate to skip
        ACP's own state changes when fast-pathing user-initiated events into
        manual-override detection.
        """
        return self._position_context_tracker.was_acp_position_context(context_id)

    def acp_position_context_count(self, *, unique: bool = False) -> int:
        """Return the number of recorded ACP-originated position-command context ids."""
        return self._position_context_tracker.acp_position_context_count(unique=unique)

    # ------------------------------------------------------------------ #
    # Stop helpers — bypass _enabled gate (shutdown / emergency paths)
    # ------------------------------------------------------------------ #

    async def stop_in_flight(self, entities: set[str] | None = None) -> list[str]:
        """Send stop_cover to every ACP-in-flight entity that supports STOP.

        Intentionally bypasses the ``_enabled`` gate — this IS the shutdown path
        and must fire before the gate closes.

        Args:
            entities: Optional subset of entity_ids to consider.  None = all
                      entries in wait_for_target.

        Returns:
            List of entity_ids that were actually stopped.

        """
        stopped: list[str] = []
        candidates = {
            eid
            for eid, s in self._state.items()
            if s.waiting and (entities is None or eid in entities)
        }
        for eid in candidates:
            s = self.state(eid)
            caps = check_cover_features(self._hass, eid)
            sent = await self._stop_tracker.try_stop_one(
                eid, caps, label="stop_in_flight"
            )
            # Whether we sent the stop or only logged "not in motion", the
            # entity is no longer in flight from ACP's perspective — clear
            # the waiting flag so the next reconciliation cycle does not
            # think a fresh command is still travelling.
            self._clear_waiting(s)
            s.sent_at = None
            if sent:
                stopped.append(eid)
        return stopped

    async def stop_all(self, entity_ids: list[str]) -> list[str]:
        """Send stop_cover to every entity in entity_ids that supports STOP.

        Used by emergency_stop — does NOT check wait_for_target (blanket stop).
        Intentionally bypasses the ``_enabled`` gate.

        Args:
            entity_ids: List of cover entity_ids to stop.

        Returns:
            List of entity_ids that were actually stopped.

        """
        stopped: list[str] = []
        for eid in entity_ids:
            caps = check_cover_features(self._hass, eid)
            if await self._stop_tracker.try_stop_one(eid, caps, label="stop_all"):
                stopped.append(eid)
        return stopped

    # ------------------------------------------------------------------ #
    # "My" position (Somfy / favorite preset)
    # ------------------------------------------------------------------ #

    async def send_my_position(self, entity_id: str, target: int) -> bool:
        """Trigger the cover's hardware-stored "My" preset via cover.stop_cover.

        Unlike stop_all/stop_in_flight this DELIBERATELY sends stop_cover to a
        stationary cover — Somfy RTS motors interpret stop-while-stationary as
        "move to My".  The caller has already verified the cover lacks
        set_cover_position and that has_stop is True.

        Records target_call / wait_for_target / _sent_at so reconciliation
        and delta logic treat this exactly like any other positioning command.

        Note: _is_cover_in_motion() is intentionally NOT called here.  That
        gate belongs to the shutdown paths (stop_all / stop_in_flight).
        Sending stop_cover to a stationary cover is the entire point of this
        method — the two paths have opposite requirements.

        Args:
            entity_id: Cover entity_id to trigger.
            target:    The position (0–100) that My represents (user-configured).

        Returns:
            True if the command was sent (or dry-run logged), False if the
            cover lacks has_stop capability.

        """
        caps = check_cover_features(self._hass, entity_id)
        if not caps_get(caps, CAP_HAS_STOP):
            self._logger.debug(
                "send_my_position: skipping %s — cover does not support STOP", entity_id
            )
            return False
        if self._dry_run:
            self._logger.info(
                "[dry_run] would stop_cover %s (My position = %d%%)", entity_id, target
            )
        else:
            await self._stop_tracker.call_stop_cover(entity_id)
        now = dt.datetime.now(dt.UTC)
        # Synthetic travel direction: read the raw prior position BEFORE the
        # target is overwritten so the open/close-only card can show motion
        # toward My during the transit window.
        prior_position = self._get_current_position(entity_id)
        s = self.state(entity_id)
        # No dispatch produced this number, so it books no provenance (issue
        # #1115). ``stop_cover`` carries no position: what lands here is the
        # user's configured My percent, which nothing resolved and no seam ever
        # expressed in a frame. Stamping it with the policy's current view would
        # attribute it to the last unrelated dispatch AND freeze that attribution
        # for every later resend — the exact provenance defect the stamp exists
        # to close, pointed the other way. ``None`` is the honest answer: the
        # policy then maps it with the install's own axis inversion, which is
        # the right frame for a raw cover-frame percent nothing resolved.
        self.set_target(entity_id, target)
        s.waiting = True
        s.sent_at = now
        # Dispatch origin for the unreacted-command guard (issue #1139) — the
        # same ``prior_position`` read just above, before ``target``
        # overwrote it, stamped beside ``sent_at`` so the two agree for this
        # dispatch. See the fuller note beside the ``_prepare_service_call``
        # writer (and ``PerEntityState.position_at_send``) for why the two
        # OTHER ``sent_at`` writers that don't restamp this field
        # (``begin_transit``, ``stop_in_flight``) are still safe.
        s.position_at_send = prior_position
        s.last_progress_at = None
        s.retry_count = 0
        s.gave_up = False
        # Issue #888: on covers with no native position axis, stash the My value
        # as the display-only assumed position so the card shows My rather than
        # ``—``. Caps was already fetched above; the helper gates on the policy
        # predicate (no-op for position-capable covers).
        self._record_assumed_if_blind(entity_id, target, caps)
        self._set_transit_direction_if_blind(entity_id, target, prior_position, caps)
        self._logger.debug(
            "send_my_position: stop_cover sent to %s (My = %d%%)", entity_id, target
        )
        return True

    # ------------------------------------------------------------------ #
    # Threshold update (called by coordinator on options change)
    # ------------------------------------------------------------------ #

    def update_threshold(self, threshold: int) -> None:
        """Update the open/close threshold.

        Args:
            threshold: New threshold value (0-100)

        """
        self._open_close_threshold = threshold

    def update_endpoint_use_open_close(self, value: bool) -> None:
        """Update the endpoint open/close substitution flag (issue #697).

        Args:
            value: When True, final targets of 100/0 fire open_cover/close_cover
                on position-capable covers instead of set_cover_position.

        """
        self._endpoint_use_open_close = value

    def update_position_tolerance(self, value: int) -> None:
        """Update the position-match (reconciliation) tolerance.

        Args:
            value: Allowed deviation between target and reported position (%).

        """
        self._position_tolerance = value

    # ------------------------------------------------------------------ #
    # State classification (manual-override detection)
    # ------------------------------------------------------------------ #

    def classify_state_change(
        self,
        event,
        *,
        ignore_intermediate_states: bool,
        target_just_reached: set[str],
        grace_mgr,
    ) -> None:
        """Classify a post-command cover state change.

        Delegates to :class:`StateClassifier`.  Mutates
        ``target_just_reached`` in place when the cover reaches its
        commanded position; clears ``wait_for_target`` (via
        :meth:`set_waiting`) when the cover has settled or stalled long
        enough that manual-override detection should run on the next
        event.  See the classifier's docstring for the full decision
        tree and the issue numbers each branch closes.
        """
        self._state_classifier.classify(
            event,
            ignore_intermediate_states=ignore_intermediate_states,
            target_just_reached=target_just_reached,
            grace_mgr=grace_mgr,
        )

    # ------------------------------------------------------------------ #
    # Capability detection
    # ------------------------------------------------------------------ #

    def get_cover_capabilities(self, entity: str) -> dict[str, bool]:
        """Get cover capabilities with fallback to safe defaults."""
        caps = check_cover_features(self._hass, entity)
        if caps is None:
            self._logger.debug("Cover %s not ready, using safe defaults", entity)
            return self._DEFAULT_CAPABILITIES.copy()
        return caps

    # ------------------------------------------------------------------ #
    # Position reading
    # ------------------------------------------------------------------ #

    def _read_position_with_capabilities(
        self, entity: str, caps: dict[str, bool], state_obj=None
    ) -> int | None:
        """Read position based on cover type and capabilities."""
        return self._policy.read_axis_value(
            self._hass, entity, caps, state_obj=state_obj
        )

    def read_position_with_capabilities(
        self, entity: str, caps: dict[str, bool], state_obj=None
    ) -> int | None:
        """Public wrapper for reading position based on cover capabilities."""
        return self._read_position_with_capabilities(entity, caps, state_obj)

    def _get_current_position(self, entity: str) -> int | None:
        """Get current position of cover (position-capable or open/close-only)."""
        caps = self.get_cover_capabilities(entity)
        return self._read_position_with_capabilities(entity, caps)

    def get_current_position(self, entity: str) -> int | None:
        """Public surface for reading the cover's current position.

        Delegates to :meth:`_get_current_position` so existing tests that mock
        the private name keep working until the cover_command split replaces
        them in commit 4.
        """
        return self._get_current_position(entity)

    def is_cover_in_transit(self, entity_id: str) -> bool:
        """Return True when HA reports the cover as actively opening or closing.

        The public transit check: the coordinator hands it to the
        manual-override engine as ``is_in_transit``, so it is part of this
        service's surface rather than an internal helper (#1274). A thin
        wrapper over
        :func:`managers.cover_command.transit.is_state_in_transit` so the
        cover-command service, the dual-axis sequencer, and the state
        classifier all consult the same string-membership rule (issue #33
        Phase 5). Callers that need to guard against stale position reads
        during a transit move delegate here rather than inlining the state
        check.
        """
        from .transit import is_state_in_transit

        state_obj = self._hass.states.get(entity_id)
        return is_state_in_transit(state_obj.state if state_obj is not None else None)

    # ------------------------------------------------------------------ #
    # Gate checks (used internally by apply_position)
    # ------------------------------------------------------------------ #

    def _check_position_delta(
        self,
        entity: str,
        target: int,
        min_change: int,
        special_positions: list[int],
        sun_just_appeared: bool = False,
    ) -> bool:
        """Return True if a command should be sent based on position delta."""
        return gates.check_position_delta(
            entity,
            target,
            min_change,
            special_positions,
            position=self._get_current_position(entity),
            logger=self._logger,
            sun_just_appeared=sun_just_appeared,
        )

    def _check_time_delta(self, entity: str, time_threshold: int) -> bool:
        """Return True if enough time has passed since last command."""
        return gates.check_time_delta(
            entity,
            time_threshold,
            last_updated=get_last_updated(entity, self._hass),
            logger=self._logger,
        )

    def _same_position_via_target_fallback(
        self,
        entity_id: str,
        position: int,
        context: PositionContext,
        *,
        plan: ServiceCallPlan | None = None,
    ) -> bool:
        """Same-position gate fallback for a target-vs-routing comparison (issue #779).

        Somfy RTS (and any open/close-only cover without genuine position
        feedback) reports HA state ``unknown``/``unavailable`` forever, so
        ``_get_current_position`` always returns ``None`` and the
        same-position gate in ``apply_position`` never sees a genuine
        reading to compare against — the exact same command gets resent on
        every update cycle even though the cover was already commanded to
        (and mechanically at) that state (issue #779).

        Falls back to the last *commanded* target (``get_target``) compared
        against this cycle's *routed decision* rather than the raw
        ``position``. Delegates to :func:`route_service_call` — the single
        source of truth for routing — instead of re-deriving the threshold
        math, so every axis (position-capable, My-preset ``stop_cover``, and
        open/close endpoint) is compared using the exact same rule that
        ``_prepare_service_call`` uses to build the outbound command
        (issue #779 follow-up regression from PR #781, which hand-rolled a
        partial copy of this math and ignored ``use_my_position``).

        Consulted when ``_current is None``, and also when ``_current`` is
        not ``None`` but is a *synthetic* mapping rather than a genuine
        reading — an ``assumed_state`` cover whose default axis is not
        position-capable (``caps_get(caps, axis.capability_key)`` is
        false), whose raw HA open/closed state was mapped straight to
        100/0 by ``get_open_close_state`` (issue #1130).
        A *resolved, genuine* ``_current`` is still compared directly
        against ``plan.routed_target`` by the caller instead (issue #1095;
        see the same-position gate's comment in ``apply_position`` for the
        "not position-capable" routing-algebra explanation of which routes
        ``routed_target`` can actually diverge from ``position`` on). A
        genuine live reading that contradicts the stored target (e.g. the
        cover reports mechanically closed while the last commanded target
        was "open") must be free to fall through and dispatch; routing it
        through the last-*commanded*-target comparison here would let a
        stale stored target mask a genuine state change. That reasoning
        does not hold for the synthetic open/close mapping — it is not a
        genuine position reading at all, so it must not be allowed to
        contradict the stored target either; falling back to the
        commanded-target comparison is the correct behavior for it too.
        This fallback's "no live reading to compare" framing therefore now
        covers both "no reading at all" and "a reading that cannot be
        trusted as a real position." The delta/time gates and
        reconciliation intentionally keep reading the real current position
        and are untouched by this fallback.

        Args:
            entity_id: Cover entity ID.
            position: This cycle's pre-routing calculated target.
            context: Current coordinator state (``use_my_position`` feeds
                routing when ``plan`` is not supplied).
            plan: Pre-computed routing plan for this ``(entity_id,
                position)`` pair — e.g. ``apply_position``'s gate-level
                ``_plan``. Reused as-is when given, instead of calling
                ``route_service_call`` again, so the gate's plan and this
                fallback's plan are provably the same object rather than two
                independent computations that happen to agree (issue #1095
                audit finding 5). Recomputed internally when omitted,
                preserving the original call contract for any other caller.

        """
        last_target = self.get_target(entity_id)
        if last_target is None:
            return False

        if plan is None:
            caps = self.get_cover_capabilities(entity_id)
            axis = self._policy.select_default_axis(caps)
            plan = route_service_call(
                entity_id,
                position,
                caps,
                axis=axis,
                use_my_position=context.use_my_position,
                open_close_threshold=self._open_close_threshold,
                endpoint_use_open_close=self._endpoint_use_open_close,
            )
        return last_target == plan.routed_target

    async def _service_secondary_axis(
        self,
        entity_id: str,
        *,
        current_position: int | None,
        context: PositionContext,
        trigger: str,
    ) -> None:
        """Give the cover-type policy a chance to move its secondary axis.

        Called from every gate where the carriage declines to move for a
        *hysteresis* reason (``same_position``, ``delta_too_small``,
        ``time_delta_too_small``). Position and tilt are independent axes
        with independent gates; a carriage delta under ``CONF_DELTA_POSITION``
        must gate only the carriage, not silently drop the secondary-axis
        target too (issue #954).

        Excludes ``context.manual_override`` the same place production gates
        it: only when ``context.force`` is not set. ``PositionContext.force``
        is documented as "skip delta/time/manual_override gates", and the
        ``same_position`` branch above is deliberately reached even while
        forced (it has no ``not context.force`` guard) — a safety /
        custom-position slot or a floor clamp must still be able to land the
        tilt on the very cycle it forces the carriage. An unforced cycle
        keeps the exclusion: manual override is genuine hands-off intent,
        not hysteresis, and moving tilt under an active override would
        regress the false-manual-override family (#927/#930).

        No-op on single-axis cover types via the base ``CoverTypePolicy``'s
        no-op ``maybe_update_tilt_only`` default — this method never branches
        on cover type itself, it only decides *that* the policy gets a
        chance, never *what* it does with it.
        """
        if (
            context.policy is not None
            and context.tilt is not None
            and not (context.manual_override and not context.force)
        ):
            await context.policy.maybe_update_tilt_only(
                entity_id,
                current_position=current_position,
                context=context,
                reason=trigger,
            )

    # ------------------------------------------------------------------ #
    # Primary entry point
    # ------------------------------------------------------------------ #

    async def apply_position(
        self,
        entity_id: str,
        position: int,
        reason: str,
        context: PositionContext,
        *,
        dispatch_token: Any = _STAMP_FROM_POLICY,
    ) -> tuple[str, str]:
        """Evaluate gates and send a cover position command if appropriate.

        This is the single entry point for all cover positioning.  The
        coordinator calls this method from every code path that wants to
        move a cover (solar update, startup, sunset, reconciliation retry,
        motion/weather timeout callbacks, etc.).

        Args:
            entity_id: Cover entity ID to control
            position: Desired target position (0-100, post-interpolation,
                post-inverse already applied by the time it arrives here)
            reason: Human-readable source ("solar", "startup", "sunset",
                "reconciliation", "force_override", ...)
            context: Current coordinator state used for gate checks
            dispatch_token: Opaque provenance stamp for ``position``, used by
                the policy's clearance gate and stored with the booked target
                for the reconciliation resend. Omitted by every seam that
                resolved ``position`` through ``resolve_entity_target``
                immediately beforehand — those get the answer
                ``policy.capture_dispatch_token`` mints right here. A caller
                whose number came from somewhere else entirely supplies its own
                (issue #1138): the policy cache ``capture_dispatch_token``
                replays describes the last RESOLUTION, so asking it about a
                number no resolve produced stamps the command with an unrelated
                dispatch's frame and inverts the gate's verdict — issue #1115's
                provenance bug, pointed at a caller that never resolves.

        Returns:
            Tuple of (outcome, detail) where outcome is "sent" or "skipped"
            and detail is the service name or skip reason.

        """
        # ----- gate checks -----
        # Three bypass channels (in order of priority):
        #   - is_safety=True: genuine safety override (force_override, weather)
        #   - bypass_auto_control=True: sanctioned one-shot transition (switch
        #     return-to-default at the moment auto_control toggles off)
        #   - force=True alone: bypasses delta/time/manual_override BUT NOT
        #     auto_control (issue #293)
        _trigger = reason
        _inverse = context.inverse_state

        # Cover-loaded boundary check (issue #342). HA may register the
        # integration before the underlying cover platform finishes loading
        # (e.g. Homematic IP) — issuing set_cover_position before the entity
        # exists triggers a HA warning and, on platforms that queue commands,
        # replays the wrong target once the entity comes online. Bypasses none
        # of the other gates: even is_safety / force=True must wait for the
        # entity to register.
        state_obj = self._hass.states.get(entity_id)
        if self.is_entity_unavailable(entity_id):
            return self._skip(
                entity_id,
                "cover_unavailable",
                position,
                trigger=_trigger,
                inverse_state=_inverse,
                current_position=None,
            )

        _current = self._get_current_position(entity_id)

        # Full mechanical endpoint forcing (issue #755, generalized to any
        # position-capable cover by #897). When the owning cover-type policy
        # flagged this update as a full endpoint (single-axis 0/100, or a
        # venetian's paired 0/0 or 100/100), the endpoint_use_open_close feature
        # is on, and the cover is not actually parked at the mechanical stop (HA
        # state not closed/open — NOT a position tolerance), bypass the
        # same-position band and the delta/time gates so route_service_call can
        # emit close_cover/open_cover (#697). This is cover-type-agnostic: the
        # flag carries the decision, the manager never inspects cover type.
        #
        # forced_endpoint is the anti-relay latch (#897/#507): a cover that
        # settles a step short and never reports the mechanical state (state
        # stays "open" at 2%) would otherwise re-force every cycle. We read the
        # latch here (old value) and write it only after a successful send, so
        # the endpoint is forced exactly once per transition. != position lets a
        # flip to the other endpoint re-fire.
        force_endpoint = (
            context.full_endpoint_target
            and self._endpoint_use_open_close
            and not self._is_at_mechanical_stop(state_obj, position)
            and self._get(entity_id).forced_endpoint != position
        )

        # Hard kill switch — blocks ALL commands, including safety overrides and
        # force=True calls.  Must be checked before any bypass branch.
        if not self._enabled:
            return self._skip(
                entity_id,
                "integration_disabled",
                position,
                trigger=_trigger,
                inverse_state=_inverse,
                current_position=_current,
            )

        # Calibration gate — a travel-time run owns the covers while it is
        # sweeping them to their mechanical stops, so nothing else may command
        # them. Sits alongside the kill switch and shares its absoluteness:
        # is_safety and force do NOT bypass it, because a command landing on a
        # coupled rail mid-sweep drives a rail into a rail, and a half-swept
        # cover is in a position nothing else has reasoned about.
        #
        # What makes that acceptable is that the run is never invisible or
        # unstoppable: the control status reports ``calibrating`` for its whole
        # duration, the options flow's Travel Time page says so and offers
        # Cancel, and the run budget ends it regardless. A user who needs the
        # covers back takes them back — a decision, rather than a collision.
        if self._calibrating:
            return self._skip(
                entity_id,
                "calibration_in_progress",
                position,
                trigger=_trigger,
                inverse_state=_inverse,
                current_position=_current,
            )

        # auto_control gate — bypassed only by is_safety or bypass_auto_control,
        # NOT by plain force=True (issue #293).
        if (
            not context.is_safety
            and not context.bypass_auto_control
            and not context.auto_control
        ):
            return self._skip(
                entity_id,
                "auto_control_off",
                position,
                trigger=_trigger,
                inverse_state=_inverse,
                current_position=_current,
            )

        # Same-position band — applies to ALL callers, including force=True and
        # is_safety=True.  Issuing set_cover_position when the cover is already
        # at the target is a true no-op that causes audible relay clicks on many
        # motors (issue #290), so we suppress it here.
        #
        # For non-endpoint targets (normal solar tracking moves) this gate uses
        # EXACT equality only — it is NOT a hysteresis band.  Movement hysteresis
        # (how big a move must be before we re-command) is owned solely by
        # _check_position_delta below, governed by the user's CONF_DELTA_POSITION.
        # Using the reconciliation tolerance for all targets conflated the two
        # concepts and suppressed legitimate small tracking moves (issue #567).
        #
        # For the two hard mechanical endpoints (0 and 100) the delta gate is
        # bypassed entirely (special-target bypass, issue #629/#127), so there is
        # no hysteresis fallback.  A motor that physically settles a few percent
        # short of a full-open/full-close endpoint would therefore be re-commanded
        # every update cycle, causing audible relay clicks (issue #507).  To
        # prevent this we apply _position_tolerance here, but ONLY when the target
        # is 0 or 100 — the literal mechanical stops, not mid-range setpoints.
        # Mid-range specials (default_height, sunset_pos, my_position) keep exact
        # equality so a within-tolerance drift from those still triggers a move.
        #
        # sun_just_appeared is the one exception: the sun transitioning in/out of
        # validity is a sentinel that we must re-confirm the cover position even
        # if it hasn't changed numerically.
        #
        # force_endpoint is the other exception (issue #755, generalized to any
        # position-capable cover by #897): a cover whose desired final state is a
        # full mechanical endpoint (single-axis 0/100, or a venetian's paired
        # 0/0 or 100/100) must NOT be swallowed by this _position_tolerance
        # carve-out — it falls through to routing so close_cover/open_cover
        # fires. Idempotency is owned by the HA-state mechanical-stop check plus
        # the forced_endpoint latch above (covers that never report the
        # mechanical state), not by tolerance, so the gap can't be reintroduced
        # here nor can it relay-click every cycle.
        #
        # `_plan` (computed directly below, right before this gate) drives a
        # second arm that widens ENTRY into this exception beyond the numeric
        # `_current == position` check (issue #779, broadened by #1095).
        # Somfy RTS covers (and any open/close-only cover without genuine
        # position feedback) sit at HA state unknown/unavailable forever, so
        # `_current` never resolves and the numeric arm above never fires —
        # the same command gets resent every cycle (#779). "not
        # `_plan.supports_position`" is broader than just "threshold-routed":
        # it also covers a position-capable cover routed to
        # open_cover/close_cover at a mechanical endpoint under
        # endpoint_use_open_close (the default), the My-preset stop_cover
        # route, and the no-capable-service (service=None) case. But
        # route_service_call sets routed_target == position on those three
        # routes by construction (routing.py), so once `_current` resolves,
        # comparing it against `_plan.routed_target` is identical to the
        # `_current == position` check above — behaviorally inert, not a
        # broadening. The open/close-threshold route is the only one where
        # routed_target genuinely diverges from position: every state on ONE
        # SIDE of open_close_threshold — above OR below, symmetrically —
        # collapses onto the same 0/100 routed_target, so the second arm
        # fires whenever a resolved `_current` already sits at that
        # collapsed target even though the raw calculated `position` drifted
        # elsewhere on the same side (issue #1095). A resolved reading that
        # CONTRADICTS the routed target must still fall through to dispatch,
        # never be masked by a stale commanded target, so the second arm
        # below only ever compares a *resolved* `_current` directly against
        # `_plan.routed_target` — it never calls
        # _same_position_via_target_fallback. That fallback (see its
        # docstring) is reserved for the third arm: `_current is None`, and,
        # per the #1130 carve-out below, a resolved `_current` that is a
        # synthetic open/close mapping rather than a genuine reading — in
        # both cases there is no trustworthy live reading to compare
        # against. Delta/time gates and reconciliation deliberately keep
        # reading the real `_current` — this routed comparison is scoped to
        # the same-position gate only.
        #
        # The second arm keeps `not _plan.supports_position` even though it
        # is currently provably redundant there (a position-capable route's
        # `_current == routed_target` always agrees with the first arm's
        # `_current == position`, by the invariant above) — kept as one
        # cheap, explicit boolean check that states the case up front and
        # defends against a future route_service_call change breaking that
        # invariant on a position-capable route.
        #
        # A third condition narrows entry into arms one and two, and widens
        # entry into the third arm's fallback, beyond "not
        # position-capable" alone: an `assumed_state` cover whose default
        # axis has NO position-capability (its `capability_key`, e.g.
        # CAP_HAS_SET_POSITION, is false) has its `_current` sourced from
        # `get_open_close_state`'s raw open/close→100/0 mapping, not a
        # genuine position reading (issue #1130). RFXtrx-style Somfy RTS
        # covers report HA state "open" after every stop_cover regardless
        # of where the motor actually parked, so a My-route move to (say)
        # 10% reads back as `_current = 100` forever — arms one and two can
        # never match (100 != 10), so the same command re-fires every
        # cycle, and a later genuine return to the default 100 is wrongly
        # swallowed as same_position because 100 == 100 even though the
        # cover physically sits elsewhere. `_current_is_assumed_mapping`
        # (computed just below, right after `_plan`) detects this shape and
        # routes it to the stored-target-vs-routed-target comparison
        # instead — the same fallback #779/#1095 already use for `_current
        # is None` — which is the correct comparison for a synthetic
        # reading rather than a genuine one.
        #
        # An explicit user command (context.user_command) must ALWAYS dispatch —
        # a user pressing Open/Close/Set from the card is never "already there"
        # as far as ACP is entitled to decide, especially on a no-feedback cover
        # whose raw HA state (open->100) diverges from the assumed display value
        # (My=50). This is distinct from the generic force=True flag, which the
        # recurring resends (custom_position, override-clear) also set and which
        # MUST stay deduped here to avoid relay clicks (issue #290/#779). So the
        # bypass keys on user_command, not force (issue #900).
        #
        # This same_position branch is ONE of three hysteresis gates that now
        # service the secondary axis via _service_secondary_axis (issue #954):
        # delta_too_small and time_delta_too_small below do too. A carriage
        # delta under CONF_DELTA_POSITION (or a too-recent command) is a
        # reason to hold the carriage still — it is not a reason to also
        # starve the tilt axis, which owns its own independent min-delta and
        # suppression gates downstream (VenetianPolicy/DualAxisSequencer).
        # sun_just_appeared re-confirms position even at the same numeric target
        # (feedback-poor covers, mid-range tracking) — but NOT when the target is
        # a hard mechanical endpoint the cover already physically occupies.
        # Re-sending close_cover/open_cover there is a true no-op on single-axis
        # covers and actively disturbs a coupled venetian's slats (issue #985).
        # The force_endpoint channel above already excludes the at-mechanical-stop
        # case via _is_at_mechanical_stop; mirror it here. No-feedback covers
        # (HA state unknown) are NOT at a mechanical stop, so their re-confirm is
        # preserved (issue #779).
        sun_reconfirm = context.sun_just_appeared and not (
            position in (POSITION_CLOSED, POSITION_OPEN)
            and self._is_at_mechanical_stop(state_obj, position)
        )

        # Routed decision for this cycle's target (issue #1095), consumed by
        # the gate's second arm just below. Computed here — after the
        # kill-switch and auto_control short-circuits above, but still ahead
        # of every use — so a disabled/auto-control-off cover skips the
        # check_cover_features + route_service_call work entirely for a
        # value it would never read (issue #1095 audit finding 4).
        # route_service_call is pure/side-effect-free (routing.py's module
        # docstring), and nothing between this line and its use by this gate
        # can invalidate it.
        #
        # TWO awaits can intervene between here and the dispatch call further
        # down, and they are treated differently on purpose:
        #
        # - The physical-clearance gate below is safe to reuse `_plan` across: a
        #   policy with no coupled entities returns from it without ever
        #   suspending, and a policy that does suspend is waiting on ANOTHER
        #   entity's travel, not on this one's `supported_features`, which is
        #   all `_plan` is derived from.
        # - The command-queue wait (issue #1189) is NOT. It can last tens of
        #   seconds while unrelated covers transmit, which is ample time for
        #   this entity to reload with different capabilities. So the queued
        #   path re-derives `_caps_for_plan`/`_plan` immediately after its wait
        #   rather than reusing what was computed here.
        _caps_for_plan = self.get_cover_capabilities(entity_id)
        _axis_for_plan = self._policy.select_default_axis(_caps_for_plan)
        _plan = route_service_call(
            entity_id,
            position,
            _caps_for_plan,
            axis=_axis_for_plan,
            use_my_position=context.use_my_position,
            open_close_threshold=self._open_close_threshold,
            endpoint_use_open_close=self._endpoint_use_open_close,
        )

        # Issue #1130 (narrowed post-audit): an assumed_state cover whose
        # default axis is genuinely NOT position-capable has its `_current`
        # sourced from the open/close→100/0 mapping (get_open_close_state),
        # not a genuine position reading. The predicate checks the axis
        # CAPABILITY (`caps_get(..., _axis_for_plan.capability_key)`) rather
        # than `_plan.supports_position` (a routing OUTCOME): a
        # position-capable cover that also sets assumed_state — an
        # MQTT/template optimistic cover, or a `cover` group containing an
        # RTS member — can still route through open_cover/close_cover under
        # endpoint_use_open_close (the default) at a mechanical endpoint,
        # yet its `_current` there IS a genuine position read and must not
        # be treated as synthetic (it would otherwise re-dispatch
        # open_cover/close_cover on every cycle and disturb a venetian's
        # slats, weakening the #985 guarantee). This mirrors the branch
        # `read_axis_value` (cover_types/base.py) itself takes when deciding
        # whether to read a genuine position attribute or fall back to
        # `get_open_close_state` — the gate should classify `_current` the
        # same way the reader that produced it did. Trust the open/close
        # mapping for the same-position gate's direct-equality arms only
        # when the cover is NOT assumed_state on a non-position-capable
        # axis; otherwise fall through to the stored-target-vs-routed-target
        # comparison (arm three, #779/#1095), which is the correct
        # comparison for a synthetic reading.
        _current_is_assumed_mapping = (
            _current is not None
            and not caps_get(
                _caps_for_plan, _axis_for_plan.capability_key, default=True
            )
            and is_assumed_state(state_obj)
        )
        # `_current` is a genuine reading (present, not a synthetic
        # open/close mapping) — the predicate all three same-position
        # comparisons below share.
        _current_is_genuine = _current is not None and not _current_is_assumed_mapping
        if (
            not sun_reconfirm
            and not force_endpoint
            and not context.user_command
            and (
                (
                    _current_is_genuine
                    and (
                        _current == position
                        or (
                            position in (0, 100) and self._at_target(_current, position)
                        )
                    )
                )
                or (
                    _current_is_genuine
                    and not _plan.supports_position
                    and _current == _plan.routed_target
                )
                or (
                    (_current is None or _current_is_assumed_mapping)
                    and self._same_position_via_target_fallback(
                        entity_id, position, context, plan=_plan
                    )
                )
            )
        ):
            # Book the target even though nothing is dispatched (issue #1158),
            # so get_diagnostics()["at_target"] and the Lovelace rails see a
            # value instead of a permanent None — for every sub-arm except
            # one. Always record `_plan.routed_target` — the module's own
            # SSOT definition of "the target" (routing.py's docstring;
            # `_prepare_service_call` records the identical value on a real
            # dispatch) — never substitute `_current`. This booking is not
            # diagnostics-only: it also makes the entity reconciliation-eligible,
            # so a later drift off the booked value resends it on the next
            # reconciliation pass exactly as it would for any other target.
            #
            # The one exception: arm 1's endpoint-tolerance sub-arm, where
            # `_current` sits within `_position_tolerance` of a 0/100
            # endpoint but is not exactly on it (e.g. `_current=98`,
            # `position=100`). There `route_service_call` forces
            # `_plan.routed_target` to the literal endpoint (100), which does
            # NOT equal `_current` — booking it would record a target the
            # cover has not actually reached. That target/actual mismatch is
            # exactly what flipped `has_recorded_target` to True and let
            # manual-override's narrower detection threshold misread the same
            # small gap as a user touch (#546/#654). Widening the
            # manual-override detector instead was considered and rejected as
            # a fix: it leaks into comparisons that have nothing to do with
            # this gate. The narrower fix scopes down to just this one
            # sub-arm: it simply does not book. ACP never dispatched anything
            # to this cover this cycle, so `target: null` is the honest
            # answer — every other arm books normally, which covers the case
            # issue #1158 actually reports.
            #
            # Verified against `route_service_call` (routing.py) that this is
            # the ONLY sub-arm where the mismatch can occur: arm 1's
            # direct-equality sub-arm (`_current == position`) always yields
            # `_plan.routed_target == _current` by construction (both the
            # endpoint-routing and plain set_position branches echo `state`
            # back unchanged when `state == _current`, and the threshold
            # branch picks the endpoint matching `state`'s own side whenever
            # `state` is already 0 or 100). That premise holds here because
            # the threshold branch runs only when the axis lacks position
            # capability, and on such an axis `_current` comes from
            # `get_open_close_state`, which returns only 0, 100, or None — so
            # `_current == position` already forces `position` into
            # `{0, 100}` too. Arm 2 requires `_current == _plan.routed_target`
            # as its own gate condition; arm 3 only fires when `_current` is
            # None or a synthetic open/close mapping, so the mismatch check's
            # leading `_current_is_genuine` guard is already False there.
            #
            # Write only on a genuine change: a repeat same_position skip that
            # re-confirms an already-booked target must not clobber the
            # dispatch_token a prior real dispatch stamped it with (#1115) —
            # set_target(dispatch_token=None) would erase that provenance.
            #
            # This guard governs the `(target, dispatch_token)` pair and nothing
            # else. The safety verdict is written just below, deliberately
            # outside it — see `_record_safety_verdict` (#1165).
            _target_would_mismatch_actual = (
                _current_is_genuine and _current != _plan.routed_target
            )
            if (
                not _target_would_mismatch_actual
                and self.get_target(entity_id) != _plan.routed_target
            ):
                self.set_target(entity_id, _plan.routed_target, dispatch_token=None)

            # THIS CYCLE'S safety verdict (issue #1165). The asymmetric rule and
            # the failure behind each half live on `_record_safety_verdict`;
            # what belongs HERE is the placement.
            #
            # BELOW the booking and OUTSIDE its value-change guard. Outside,
            # because that guard suppresses the write on exactly the cycles
            # that re-confirm an unchanged target — where a verdict freezes.
            # Below, because by then every arm that books has made the booked
            # target this cycle's routed target (including when the guard
            # suppressed the write for already being equal), so those arms
            # grant normally. Only the withheld-booking sub-arm can leave a
            # DIFFERENT number booked, and there the grant declines.
            #
            # And ABOVE `_service_secondary_axis`, which on a venetian may
            # rebase the target — one of the verdict-blind `set_target` sites
            # listed on the field, and the one reachable from this very cycle.
            self._record_safety_verdict(entity_id, context, _plan.routed_target)

            # Secondary axis LAST: on a venetian this may rebase the target
            # via set_commanded_position (== set_target) after a tilt-only
            # send back-drives the carriage (#33/#187), and that rebase must
            # have the last word over the booking above, not be clobbered by
            # it (reopens #33 otherwise).
            await self._service_secondary_axis(
                entity_id,
                current_position=_current,
                context=context,
                trigger=_trigger,
            )
            return self._skip(
                entity_id,
                "same_position",
                position,
                trigger=_trigger,
                inverse_state=_inverse,
                current_position=_current,
            )

        if not context.force and not force_endpoint:
            # One-shot limit latch (issue #1350): PR #763 (#474) put the
            # active min/max limit in context.special_positions so a cover
            # can reach its configured floor/ceiling even under the delta
            # threshold — but that membership test is stateless, so it
            # re-fires forever on hardware that settles a point or two off
            # the commanded limit (e.g. a coupled venetian whose tilt
            # back-drives the carriage). Once this limit has already been
            # dispatched to (``snapped_limit`` latched from a prior
            # successful send, armed below), drop it from the effective
            # special-positions list so the ordinary delta gate — the
            # user's CONF_DELTA_POSITION — resumes ownership. Mirrors the
            # forced_endpoint anti-relay latch's read-before/arm-after
            # shape; see PerEntityState.snapped_limit for why it is not the
            # same field.
            #
            # The latch also covers the other mid-range specials
            # (default_height, sunset_pos, my_position): the same back-drive
            # re-sent a venetian's sunset position every delta_time cycle.
            _delta_specials = context.special_positions
            if (
                _is_latchable_special(position, context)
                and self._get(entity_id).snapped_limit == position
            ):
                _delta_specials = [p for p in _delta_specials if p != position]
            if not self._check_position_delta(
                entity_id,
                position,
                context.min_change,
                _delta_specials,
                sun_just_appeared=context.sun_just_appeared,
            ):
                _delta = abs(_current - position) if _current is not None else None
                # Issue #954: the carriage delta gates only the carriage. The
                # tilt axis is independent and owns its own gates downstream
                # (VenetianPolicy.maybe_update_tilt_only ->
                # DualAxisSequencer.update_tilt_only's target-unchanged dedup
                # and min-delta check) — give it the same chance the
                # same_position branch above already gives it, before this
                # skip drops the carriage command.
                #
                # Same verdict rule as that branch, for the same reason and in
                # the same position (before the secondary axis can rebase the
                # target): a carriage-hysteresis hold is not a safety decision,
                # and leaving the previous cycle's verdict standing is what
                # #1165 reports. This gate books nothing, so the booked number
                # is whatever an earlier decision left — which is exactly why
                # the grant half tests it rather than assuming it.
                self._record_safety_verdict(entity_id, context, _plan.routed_target)
                await self._service_secondary_axis(
                    entity_id,
                    current_position=_current,
                    context=context,
                    trigger=_trigger,
                )
                return self._skip(
                    entity_id,
                    "delta_too_small",
                    position,
                    trigger=_trigger,
                    inverse_state=_inverse,
                    current_position=_current,
                    extras={
                        "position_delta": _delta,
                        "min_delta_required": context.min_change,
                    },
                )

            if not self._check_time_delta(entity_id, context.time_threshold):
                _elapsed = self._elapsed_minutes(entity_id)
                # Issue #954: delta_time is a carriage rate-limiter, not a
                # tilt gate — same reasoning as delta_too_small above. A rate
                # limiter is not a safety decision either, so the verdict is
                # recorded here too (#1165).
                self._record_safety_verdict(entity_id, context, _plan.routed_target)
                await self._service_secondary_axis(
                    entity_id,
                    current_position=_current,
                    context=context,
                    trigger=_trigger,
                )
                return self._skip(
                    entity_id,
                    "time_delta_too_small",
                    position,
                    trigger=_trigger,
                    inverse_state=_inverse,
                    current_position=_current,
                    extras={
                        "elapsed_minutes": _elapsed,
                        "time_threshold_minutes": context.time_threshold,
                    },
                )

            if context.manual_override:
                # Manual override is genuine hands-off intent, not a hysteresis
                # gate (issue #954 scope decision). This branch only runs
                # inside `if not context.force`, so `context.force` is False
                # by construction here — _service_secondary_axis's guard
                # (`not (manual_override and not force)`) therefore still
                # excludes the tilt axis, matching the exclusion this branch
                # itself enforces for the carriage. The user gets the cover,
                # both axes, until the override clears — UNLESS a forced
                # cycle (safety / custom-position slot, floor clamp) reaches
                # the tilt axis via the same_position branch above, which is
                # intentional: see _service_secondary_axis's docstring. The
                # delta branches are not force-reachable; a forced cycle
                # falls through to the send path instead.
                return self._skip(
                    entity_id,
                    "manual_override",
                    position,
                    trigger=_trigger,
                    inverse_state=_inverse,
                    current_position=_current,
                )

        # ----- physical-clearance gate -----
        # Cover-type policy question: may this entity be driven to `position`
        # right now? A cover type whose entities are physically coupled may need
        # one of them to move first — the Model C day/night middle rail cannot
        # travel past its bottom rail (issue #1115). Cover-type-agnostic,
        # exactly like the ``full_endpoint_target`` flag: the bool carries the
        # decision and this service never inspects the cover type. Every other
        # policy answers True unconditionally.
        #
        # Asked HERE, ahead of _prepare_service_call, because withheld means
        # SKIPPED and a skip must leave NOTHING behind: _prepare_service_call
        # books the outbound command (target, waiting, sent_at, the command
        # grace window, the on_command_sent tick), and every one of those has a
        # live consequence for a command that never goes out — the grace window
        # suppresses genuine manual-override detection, ``waiting`` makes the
        # next reconciliation pass skip the entity, and once it lapses A2 raises
        # "cover not moving" about a rail ACP is deliberately holding still.
        # Nothing recorded, nothing to unwind. The policy latches the withheld
        # command (``has_pending_secondary_axis``) so a later cycle re-attempts
        # it.
        #
        # This is the go/no-go question ONLY — the pre-send SIDE EFFECTS
        # (venetian's tilt-first) stay in ``before_position_command`` below,
        # which is why they can keep running after the dry-run gate while the
        # decision runs before it.
        #
        # Skipped entirely in a dry run: the answer is a wall-clock wait on a
        # physical rail, and a simulated command moves nothing for it to wait on
        # — the dry-run gate below owns that path.
        #
        # The policy's provenance stamp for THIS dispatch is taken first, ONCE,
        # and used for both the gate and the booking below (issue #1115). Taken
        # before the gate rather than at the booking because the gate may await
        # a physical rail for its whole budget, and a policy's per-cycle view can
        # be restated by another cycle across that await — reading it twice would
        # stamp the booked target with a dispatch that did not produce it, which
        # is the exact provenance bug this stamp exists to close. Opaque here:
        # this service stores and replays it, never interprets it.
        #
        # A caller that minted its own stamp keeps it: it knows where its number
        # came from and this policy cache does not (issue #1138).
        if dispatch_token is _STAMP_FROM_POLICY:
            dispatch_token = (
                None
                if context.policy is None
                else context.policy.capture_dispatch_token(entity_id)
            )
        if (
            not self._dry_run
            and context.policy is not None
            and not await context.policy.await_dispatch_clearance(
                entity_id,
                position=position,
                reason=reason,
                dispatch_token=dispatch_token,
            )
        ):
            return self._skip(
                entity_id,
                "policy_deferred",
                position,
                trigger=_trigger,
                inverse_state=_inverse,
                current_position=_current,
            )

        # ----- command-queue gate (issue #1189) -----
        # Take this cover's turn on its named dispatch queue, so covers sharing
        # a one-way radio never key a frame at the same moment. Unqueued covers
        # — the overwhelming majority — return from the helper without
        # suspending, which is what makes "zero regression for the 99%" a
        # property of the code rather than an aspiration.
        #
        # Placement is load-bearing in BOTH directions, and neither boundary is
        # a matter of taste:
        #
        # - AFTER ``await_dispatch_clearance`` above, or Model C day/night
        #   DEADLOCKS (issue #1115): the middle rail would hold the queue slot
        #   while waiting for the bottom rail, and the bottom rail could not
        #   acquire the slot to transmit. The clearance gate's own timeout would
        #   eventually break it — after a spurious ``policy_deferred`` skip on
        #   every raise.
        # - BEFORE ``_prepare_service_call`` below, because that call BOOKS the
        #   command: the cover entity's ``last_updated`` (which
        #   ``_check_time_delta`` reads via ``get_last_updated`` — issue #853),
        #   ``waiting``, and the 5 s command grace window (issue #1139,
        #   whose reporter measured backend queue waits of 10.6 / 20.9 / 33.7 s
        #   — 2× to 7× that window). A wait placed after the booking would start
        #   both clocks at DECISION time, silently shortening the min-interval
        #   cooldown and landing every queued command outside its own grace
        #   window. Booking after the wait means both clock from real transmit
        #   time and #1139 is untouched.
        #
        # ``dispatch_token`` was captured above, before either await, for the
        # documented reason that a policy's per-cycle view can be restated
        # across one — so #1115's provenance rule holds unchanged with a second
        # await here (#1138).
        _proceed, _queue_grant = await self._acquire_queue_slot(
            entity_id,
            head_of_line=context.is_safety or context.user_command,
        )
        if not _proceed:
            # A newer decision for this same entity took our place while we
            # waited. Skipping is the point: transmitting now would put a
            # 20-second-stale target on the air.
            return self._skip(
                entity_id,
                "superseded_in_queue",
                position,
                trigger=_trigger,
                inverse_state=_inverse,
                current_position=_current,
            )
        # Everything from the grant to the position service call runs INSIDE the
        # queue slot, and the single ``finally`` below hands it back on EVERY
        # path out — the early skips, an exception, and an outright task
        # cancellation alike. One acquire, one release: a second release for the
        # same dispatch would hand the NEXT member's slot away, and a missed one
        # strands the slot until this entity happens to dispatch again, at which
        # point every other member burns its whole budget before transmitting —
        # unspaced and simultaneous, the exact collision this feature prevents.
        #
        # Deliberately narrow at the far end: the venetian settle+tilt tail in
        # ``after_position_command`` below waits for a physical rail (capped at
        # ``VENETIAN_POSITION_SETTLE_TIMEOUT_SECONDS`` = 60 s) before it keys its
        # tilt frame, so holding the slot across it would starve every other
        # cover on the queue — and issue #1115's day/night guard depends on the
        # tail NOT holding it. The tail therefore reports its own frame to the
        # queue instead (``mark_external_transmit``, from ``_send_tilt_command``)
        # so the next member spaces against it rather than keying on top of it.
        _transmitted = False
        try:
            if _queue_grant is not None:
                # Two staleness mitigations, both consequences of the wait above:
                #
                # The cover may have gone away while we waited. Nothing has been
                # booked yet, so this is a clean skip with nothing to unwind —
                # the same reason the clearance gate sits ahead of the booking.
                if self.is_entity_unavailable(entity_id):
                    return self._skip(
                        entity_id,
                        "cover_unavailable",
                        position,
                        trigger=_trigger,
                        inverse_state=_inverse,
                        current_position=_current,
                    )
                # And the routing decision is re-derived rather than reused. The
                # comment where `_plan` is first built enumerates the ONE await
                # that could intervene; the queue wait is a second, and unlike
                # the clearance gate it can last tens of seconds — long enough
                # for the entity to reload with a different `supported_features`.
                _caps_for_plan = self.get_cover_capabilities(entity_id)
                _axis_for_plan = self._policy.select_default_axis(_caps_for_plan)
                _plan = route_service_call(
                    entity_id,
                    position,
                    _caps_for_plan,
                    axis=_axis_for_plan,
                    use_my_position=context.use_my_position,
                    open_close_threshold=self._open_close_threshold,
                    endpoint_use_open_close=self._endpoint_use_open_close,
                )

            # ----- send command -----
            # Reuses _caps_for_plan/_plan from the gate above (issue #1095 audit
            # finding 5) instead of a fresh get_cover_capabilities +
            # route_service_call — safe for the reason spelled out where `_plan`
            # is built, and re-derived just above on the one path (a queue wait)
            # where that reasoning no longer holds.
            service, service_data, supports_position = self._prepare_service_call(
                entity_id,
                position,
                context.inverse_state,
                caps=_caps_for_plan,
                plan=_plan,
                is_safety=context.is_safety,
                outside_window_constraint=context.outside_window_constraint,
                use_my_position=context.use_my_position,
                dispatch_token=dispatch_token,
            )
            if service is None:
                return self._skip(
                    entity_id,
                    "no_capable_service",
                    position,
                    trigger=_trigger,
                    inverse_state=_inverse,
                    current_position=_current,
                )

            # ----- dry-run gate -----
            if self._dry_run:
                self._logger.info(
                    "[dry_run] would send cover.%s %s → %s%%",
                    service,
                    entity_id,
                    position,
                )
                self._track_action(
                    entity_id,
                    service,
                    position,
                    supports_position,
                    context.inverse_state,
                    trigger=_trigger,
                    force=context.force,
                    is_safety=context.is_safety,
                )
                self._diag.last_cover_action["dry_run"] = True
                return self._skip(
                    entity_id,
                    "dry_run",
                    position,
                    trigger=_trigger,
                    inverse_state=_inverse,
                    current_position=_current,
                    extras={"would_send_service": service},
                )

            self._logger.info(
                "[%s] Positioning %s → %s%%",
                reason,
                entity_id,
                position,
            )

            # Cover-type policy hook: dual-axis covers (venetian) pre-send tilt
            # on opening transitions so the actuator's slats are at the target
            # angle before the carriage starts moving (issue #33). Default
            # policies are no-ops. Pure SIDE EFFECT — the go/no-go decision was
            # settled by ``await_dispatch_clearance`` above, before anything
            # about this command was recorded. Inside the slot because on a
            # venetian it is itself a transmission — and that frame reports
            # itself to the queue, so an exception raised here still leaves the
            # spacing honest without this dispatch having to claim a position
            # frame it never sent.
            if context.policy is not None:
                await context.policy.before_position_command(
                    self,
                    entity_id,
                    service=service,
                    position=position,
                    context=context,
                    reason=reason,
                )

            ctx = Context()
            self._position_context_tracker.record(ctx.id)
            # Set BEFORE the await, so the release below reports a transmission
            # on the failure path too: HA raising — or the task being cancelled
            # mid-call — does not prove the backend never keyed the radio, and
            # claiming the air was free when it may not have been is the one
            # error this feature exists to avoid. The gap is cheap; a collision
            # is not.
            _transmitted = True
            try:
                await self._hass.services.async_call(
                    COVER_DOMAIN, service, service_data, context=ctx
                )
            except HomeAssistantError as err:
                self._logger.warning(
                    "Service call %s.%s failed for %s: %s",
                    COVER_DOMAIN,
                    service,
                    entity_id,
                    err,
                )
                # The target was booked (with ``waiting``) before the call,
                # because a command normally IS in flight by the time control
                # reaches here. This one demonstrably is not, and leaving the
                # flag set claims a motion nobody can observe ending: the
                # transit-timeout backstop holds it for ~45 s, during which a
                # physically coupled cover type reads it as "the partner rail is
                # on its way" and releases a follower into a rail that never
                # moved.
                #
                # The TARGET is deliberately kept, but NOT because anything is
                # guaranteed to resend it — ``run_reconciliation_pass`` is gated
                # on ``enable_position_matching``, which defaults OFF (#591), so
                # on a default install nothing does. It is kept because it is
                # still the honest record of what this entity was last asked
                # for: the delta gates, the diagnostics and a later resend all
                # read it, and dropping it would make ACP forget a command the
                # user gave. Only the CLAIM OF MOTION is false here, so only
                # that is withdrawn.
                self.set_waiting(entity_id, False)
                return self._skip(
                    entity_id,
                    "service_call_failed",
                    position,
                    trigger=_trigger,
                    inverse_state=_inverse,
                    current_position=_current,
                )
        finally:
            self._release_queue_slot(_queue_grant, transmitted=_transmitted)

        self._track_action(
            entity_id,
            service,
            position,
            supports_position,
            context.inverse_state,
            trigger=_trigger,
            force=context.force,
            is_safety=context.is_safety,
            queue_grant=_queue_grant,
        )

        # Anti-relay latch bookkeeping (#897/#507). Arm the latch to the forced
        # endpoint so a cover that never reports the mechanical state (state
        # stays "open" a step short of 0) isn't re-forced next cycle. Clear it on
        # any non-endpoint move so a later endpoint command re-fires exactly once.
        if force_endpoint:
            self.state(entity_id).forced_endpoint = position
        elif position not in (POSITION_CLOSED, POSITION_OPEN):
            self.state(entity_id).forced_endpoint = None

        # Limit latch bookkeeping (issue #1350). Arm it to the dispatched
        # position when that position is a configured always-enforced limit,
        # so the NEXT approach to the same limit is narrowed to the ordinary
        # delta gate above. Clear it otherwise, so a later approach to
        # EITHER limit (a flip from floor to ceiling, or a resend after an
        # intervening mid-range move) re-fires because the latched value no
        # longer matches. Written only after a successful send — a dry-run
        # or a cycle that skipped above never reaches this line, matching
        # forced_endpoint's own "arm/clear on dispatch only" contract.
        #
        # Deliberately NOT unified with the forced_endpoint bookkeeping just
        # above (no-duplication guideline, audited): forced_endpoint's write
        # is a THREE-way rule keyed off a routing decision made earlier this
        # cycle (`force_endpoint`, itself one conjunct of a four-part
        # boolean mixing `context.full_endpoint_target`,
        # `_endpoint_use_open_close`, and `_is_at_mechanical_stop`) — arm iff
        # this dispatch WAS a forced endpoint-route, clear iff the dispatch
        # landed mid-range, otherwise leave untouched. snapped_limit's write
        # is a plain two-way function of `position` alone: no dependency on
        # how this cycle got here, and no third "leave it" branch. The reads
        # differ the same way — forced_endpoint gates WHICH HA SERVICE gets
        # called (open_cover/close_cover vs. set_cover_position), snapped_limit
        # gates WHICH POSITIONS the delta gate is allowed to bypass. A shared
        # helper would need parameters for the stored field, the arm
        # predicate, and the clear predicate, at which point it is generic
        # get/set plumbing wrapped around two one-liners — replacing two
        # auditable, independently issue-numbered invariants with an
        # abstraction that hides the very rule each latch exists to state.
        self.state(entity_id).snapped_limit = (
            position if _is_latchable_special(position, context) else None
        )

        # Cover-type policy hook: dual-axis covers (venetian) run their
        # settle+tilt sequence here. Default policies are no-ops, so vertical /
        # awning / tilt covers carry zero overhead.
        if context.policy is not None:
            await context.policy.after_position_command(
                self,
                entity_id,
                service=service,
                position=position,
                context=context,
                reason=reason,
            )

        return "sent", service

    # ------------------------------------------------------------------ #
    # Command-queue slot (issue #1189)
    #
    # ONE acquire and ONE release, shared by every seam that transmits a
    # position: the main dispatch in ``apply_position`` and the reconciliation
    # resend in ``_execute_command``. Mirroring the acquire/release pair per
    # call site is exactly how one of them ends up forgetting to release.
    # ------------------------------------------------------------------ #

    async def _acquire_queue_slot(
        self,
        entity_id: str,
        *,
        head_of_line: bool,
        resend: bool = False,
        budget: float = COMMAND_QUEUE_MAX_WAIT_SECONDS,
    ) -> tuple[bool, QueueGrant | None]:
        """Take this entity's turn on its command queue, if it has one.

        Returns ``(proceed, grant)``.

        ``proceed`` is False when this reservation lost its place to a fresher
        decision for the SAME entity, and the caller must then record a
        ``superseded_in_queue`` skip having booked nothing.

        ``resend=True`` marks a reconciliation re-booking. It changes the
        acquisition in one way and one way only: the resend STANDS DOWN for a
        live dispatch already waiting on this entity rather than displacing it,
        because the resend carries the older number and evicting the newer one
        would put a stale frame on a one-way radio. It otherwise queues and
        waits exactly like a dispatch — what keeps the pass bounded is
        ``budget``, which the pass sizes from what is left of its OWN
        allowance, not a refusal to wait at all.

        ``grant`` is None both when there is no queue and on the dry-run path,
        so the release below is a no-op there. A dry run is skipped
        deliberately: it sends nothing, so taking a turn would make a simulated
        cycle delay every real one.

        An unqueued cover never suspends here — this coroutine returns without
        awaiting anything — which is what keeps its dispatch path identical to
        the behaviour before the queue existed.
        """
        if self._queue is None or self._dry_run:
            return True, None
        # The SAME predicate the reconciliation pass reads, not a second copy of
        # the rule — the two must never disagree about whether this resend even
        # attempts its turn. Re-asserted here so the guarantee holds for every
        # caller of this seam, including one that never asked.
        if resend and self._resend_stands_down(entity_id, budget=budget):
            return False, None
        grant = await self._queue.acquire(
            entity_id,
            head_of_line=head_of_line,
            budget=budget,
        )
        if grant is None:
            return False, None
        return True, grant

    def _resend_stands_down(self, entity_id: str, *, budget: float) -> bool:
        """Whether a reconciliation resend for this entity would yield its turn.

        ``budget`` is what remains of the pass's own wait allowance. Standing
        down means "this turn costs more than the pass can still afford", NOT
        "the queue is not idle this instant" — the spacing a pass's own previous
        resend started is exactly the wait it should be willing to sit out, and
        treating it as a refusal is what limited a pass to a single frame.

        Advisory. The pass asks it to avoid entering a wait it cannot pay for;
        whether a retry was consumed is decided by what ``_execute_command``
        reports afterwards, so this reading going stale during the wait costs
        nothing.

        Unqueued and dry-run instances never stand down, so the pass behaves
        exactly as it did before the queue existed.
        """
        if self._queue is None or self._dry_run:
            return False
        return self._queue.resend_stands_down(entity_id, budget=budget)

    def _reconciliation_queue_budget(self) -> float:
        """Total seconds one reconciliation pass may spend waiting on the queue.

        A fraction of the pass's OWN interval, so a user who slows reconciliation
        down gets proportionally more room rather than the same fixed sliver.
        The remainder of the interval is deliberate slack: the transmissions
        themselves happen outside this allowance, and a pass must still finish
        before the next one starts.
        """
        return self._check_interval_minutes * 60.0 * COMMAND_QUEUE_PASS_BUDGET_FRACTION

    def _resend_wait_allowance(self, deadline: float) -> float:
        """Cap one resend's wait at the pass's remainder and the per-command ceiling.

        Two ceilings, because they bound different failures. ``deadline`` is the
        pass's own overlap guard — the whole pass, summed across every entity it
        resends. ``COMMAND_QUEUE_MAX_WAIT_SECONDS`` is the per-command bounded-wait
        invariant, which still applies to each acquisition individually: a pass
        running on a 30-minute interval must not let one entity sit in the queue
        for a quarter of an hour just because its allowance would permit it.
        """
        return min(max(0.0, deadline - monotonic()), COMMAND_QUEUE_MAX_WAIT_SECONDS)

    def _queue_diagnostic_fields(self, grant: QueueGrant | None) -> dict:
        """Return the four per-dispatch queue fields, or ``{}`` when unqueued.

        "Why did this cover move eight seconds late" is the question this
        feature creates, and it needs an answer in the data rather than in a
        log guess. ``waited_seconds`` is exactly ``0.0`` when nothing was
        awaited, which is what makes ``immediate`` a fact rather than a
        threshold.
        """
        if self._queue is None or grant is None:
            return {}
        if grant.budget_expired:
            outcome = "budget_expired"
        elif grant.waited_seconds > 0.0:
            outcome = "waited"
        else:
            outcome = "immediate"
        return {
            "queue_name": self._queue.name,
            # THIS dispatch's own wait, not the whole gap: the spacing clock
            # started at the previous transmit, so the sleep taken here is the
            # remainder of it.
            "queue_wait_seconds": round(grant.waited_seconds, 3),
            "queue_outcome": outcome,
            "queue_depth_at_enqueue": grant.depth_at_enqueue,
        }

    def mark_queue_external_transmit(self) -> None:
        """Tell the command queue about a frame the slot did not gate.

        The counterpart to :meth:`_release_queue_slot` for transmissions that
        deliberately run outside a slot: a stop (interactive, must not wait out
        someone else's gap) and the dual-axis tilt tail (waits on a physical
        rail for up to a minute, so holding the slot across it would starve the
        queue). Both still key the radio, so both report it and the NEXT queued
        member spaces against them instead of assuming the air was free.

        No-op for an unqueued instance, which is what lets the transmitting
        code call it unconditionally.
        """
        if self._queue is not None:
            self._queue.mark_external_transmit()

    def _release_queue_slot(
        self, grant: QueueGrant | None, *, transmitted: bool
    ) -> None:
        """Hand the queue slot back. No-op for an unqueued or dry-run dispatch.

        ``transmitted`` is what starts the gap: a command that never went out
        owes the next member nothing, so a withheld dispatch must not make
        everyone else wait for air that was never used.

        Keyed on the GRANT, never on the entity id: two acquisitions for one
        entity can be live at once, and only the grant knows which of them
        actually holds the slot.
        """
        if grant is not None and self._queue is not None:
            self._queue.release(grant, transmitted=transmitted)

    # ------------------------------------------------------------------ #
    # Position-tolerance helpers
    # ------------------------------------------------------------------ #

    def _at_target(self, actual: int, target: int) -> bool:
        """Return True if *actual* is within ``_position_tolerance`` of *target*.

        Single source of truth for the "close enough" predicate used by
        check_target_reached, run_reconciliation_pass, get_diagnostics, and
        the same-position gate in apply_position (endpoint-only tolerance).
        """
        return abs(actual - target) <= self._position_tolerance

    def _is_at_mechanical_stop(self, state_obj, position: int) -> bool:
        """Return True if the cover is parked at the full mechanical stop.

        Idempotency check for the issue #755 endpoint forcing: uses the HA
        entity *state* (``closed`` for 0, ``open`` for 100) rather than position
        tolerance, matching hardware that reports closed/open only at the exact
        endpoint. Returns False for any non-endpoint target.
        """
        if position == POSITION_CLOSED:
            return state_obj is not None and state_obj.state == STATE_CLOSED
        if position == POSITION_OPEN:
            return state_obj is not None and state_obj.state == STATE_OPEN
        return False

    # ------------------------------------------------------------------ #
    # Target-reached notification (called by coordinator state-change handler)
    # ------------------------------------------------------------------ #

    def check_target_reached(
        self, entity_id: str, reported_position: int | None
    ) -> bool:
        """Check whether cover has reached its target within tolerance.

        Called from the coordinator's cover-state-change handler whenever
        the cover entity reports a new position.  Uses tolerance instead of
        exact equality so covers that round to 5% increments don't get
        stuck with ``wait_for_target=True`` forever.

        Args:
            entity_id: Cover entity ID
            reported_position: Position reported by the cover entity

        Returns:
            True if target reached (wait_for_target cleared), False otherwise.

        """
        s = self._state.get(entity_id)
        if s is None or s.target is None:
            return False

        if reported_position is None:
            return False

        target = s.target
        if self._at_target(reported_position, target):
            self._clear_waiting(s)
            s.retry_count = 0
            self._logger.debug(
                "Target reached for %s (reported=%s target=%s)",
                entity_id,
                reported_position,
                target,
            )
            return True

        return False

    def is_target_unreached(self, entity_id: str) -> bool:
        """Read-only A2 predicate: True iff a commanded cover has settled off-target.

        True when a target is set, the cover is no longer ``waiting`` (its
        transit / grace window elapsed — a still-moving cover returns False),
        the entity is not under manual override, its position reads, and it is
        outside tolerance of the target. Reuses :meth:`_at_target` (the exact
        seam :meth:`check_target_reached` uses — no re-derived tolerance).

        NO side effects — never clears ``waiting`` or resets ``retry_count``,
        and uses :meth:`_get` (the non-inserting accessor) so polling an
        unknown entity does not pollute ``_state``. Called every cycle from the
        coordinator health path (issue #990).

        Two quiet-cases (issue #990 audit):

        * Dry-run: ``_prepare_service_call`` sets ``target``/``waiting`` BEFORE
          the dry-run gate returns, so the flags reflect a simulated command,
          not a real one. Never nag about a cover ACP never actually commanded.
        * Unverifiable surface: a cover that cannot report the granular axis it
          was commanded on can only ever report an endpoint (0/100), so a
          non-endpoint ("My" preset) target can never register as reached. We
          cannot verify "unreached" there, so stay quiet. Gates on the *default
          axis* the position read and command routing resolve via
          :meth:`CoverTypePolicy.select_default_axis` (honouring the tilt
          fallback) — NOT the primary position axis — so a blind/venetian
          driven through ``set_cover_tilt_position`` (``has_set_position=False,
          has_set_tilt_position=True``) reads a granular ``current_tilt_position``
          and stays verifiable. Never a cover-type branch.
        """
        if self._dry_run:
            return False
        s = self._get(entity_id)
        if s.target is None or s.waiting:
            return False
        if entity_id in self._manual_override_entities:
            return False
        actual = self._get_current_position(entity_id)
        if actual is None:  # unreadable → A1 owns availability; A2 stays quiet
            return False
        caps = self.get_cover_capabilities(entity_id)
        # Gate on the SAME capability signal the position read/command routing
        # uses — the default axis's capability key (which honours the tilt
        # fallback) — so "can this cover verify a granular target?" is answered
        # consistently with how it is read and commanded. A cover that cannot
        # report the axis it was commanded on can only surface an endpoint.
        #
        # That question and "must a resend of this target re-route through
        # stop_cover?" (``_execute_command``, issue #1134) are the SAME
        # predicate — both ask whether the booked number is a My preset — so
        # both delegate to ``is_my_preset_target`` rather than restating the
        # formula.
        axis = self._policy.select_default_axis(caps)
        if is_my_preset_target(caps, axis, s.target):
            return False
        return not self._at_target(actual, s.target)

    # ------------------------------------------------------------------ #
    # Reconciliation timer
    # ------------------------------------------------------------------ #

    async def run_reconciliation_pass(self, now: dt.datetime) -> None:
        """Periodic reconciliation: re-send target if cover missed it.

        Runs every ``check_interval_minutes``. Calls the optional ``on_tick``
        callback first (used by coordinator for time window transition checks).

        For each tracked entity — the numbering below is the ONE the inline
        ``# N.`` comments in the loop body use, so every "step N" cross-reference
        in this file, ``state_store.py`` and ``coordinator.py`` names the same
        gate:

        1. If ``wait_for_target`` has been True for >30 s → force-clear it
           (timeout fallback for covers that never report final position); if it
           is still True and inside that window → the cover is moving, skip.
        2. If entity is in ``_manual_override_entities`` → skip resend so
           reconciliation does not fight the user's intentional move.
           Safety handlers (force override, weather) overwrite ``target_call``
           via ``apply_position(is_safety=True)`` so they are always protected.
        3. If ``_auto_control_enabled`` is False and ``PerEntityState.is_safety``
           is False → skip.  Safety targets (set via
           ``apply_position(is_safety=True)``) are still resent so covers reach
           a safe position regardless of the automatic control toggle.
        4. If ``_in_time_window`` is False and the entity carries no licence to
           act out there (``PerEntityState.acts_outside_clock_window`` — a
           safety target, or one booked under an admitted outside-window
           constraint, issue #943 item B) → skip.  Prevents stale daytime
           targets from being resent overnight.
        5. If the cover is in transit → skip; HA's reported position lags a
           physical move, and the state change when it stops runs this path
           again.
        6. Read the actual position; skip when it is unreadable.
        7. Compare it to ``target_call`` within tolerance; on a match reset the
           retry count and stop.
        8. On a mismatch, resend only when position matching is enabled
           (issue #591), and only while ``retry_count`` is under ``max_retries``.
        9. Ask the cover-type policy whether the entity is physically clear to
           move; withhold if not, otherwise resend the same target.

        Note: reconciliation does *not* go through the ``apply_position`` gate
        checks — the target was already validated when ``apply_position`` was
        called. It DOES honour the policy's dispatch order and its
        physical-clearance answer, because those describe the hardware rather
        than the decision that produced the target: a Model C day/night middle
        rail cannot travel past its bottom rail no matter which timer asked it
        to (issue #1115).

        """
        # Coordinator hook: time window transition checks, etc.
        if self._on_tick is not None:
            await self._on_tick(now)

        # Hard kill switch — skip ALL reconciliation when integration is disabled.
        if not self._enabled:
            return

        # A travel-time calibration run drives covers to their endpoints through
        # ``_execute_command``, which books a target like any other dispatch.
        # Left running, this pass would see those targets, judge the mid-sweep
        # cover "off target", and resend — racing the run's own legs and
        # corrupting the timings it is there to measure.
        if self._calibrating:
            return

        # Same policy-mandated dispatch order as every other fan-out seam
        # (issue #1115): a Model C day/night shade's bottom rail must be resent
        # before its middle rail, which cannot physically travel past it.
        # Identity for every cover type whose entities are independent.
        recorded = dict(self.iter_targets())
        # The pass's own overlap guard (issue #1189). One allowance for the whole
        # pass, spent across every entity it resends, rather than a fresh
        # per-entity ceiling: N entities each entitled to
        # COMMAND_QUEUE_MAX_WAIT_SECONDS is N x 30 s against a 60 s interval, and
        # HA re-arms that interval listener before dispatching each fire as its
        # own background task — so an unbounded pass is still running when the
        # next one starts and the two mutate the same ``PerEntityState``.
        queue_deadline = monotonic() + self._reconciliation_queue_budget()
        for entity_id in self._policy.order_for_dispatch(recorded):
            target = recorded[entity_id]
            s = self.state(entity_id)
            s.last_reconcile_at = now

            # 1. Timeout: clear stuck wait_for_target
            if s.waiting:
                elapsed = self._transit_elapsed_without_progress(entity_id, now)
                if elapsed is not None:
                    if elapsed > self._wait_for_target_timeout_seconds:
                        self._logger.debug(
                            "wait_for_target timeout for %s (elapsed %.0fs > %ds) — clearing",
                            entity_id,
                            elapsed,
                            self._wait_for_target_timeout_seconds,
                        )
                        self._clear_waiting(s)
                    else:
                        # Cover still expected to be moving
                        continue
                else:
                    continue  # No sent_at recorded yet

            # 2. Skip entities under manual override — the user moved the cover
            # intentionally; resending the integration's stale target would fight
            # the user.  Safety handlers (force override, weather) bypass this by
            # calling apply_position(is_safety=True) which overwrites target
            # with the safety position, so they are always protected by reconciliation.
            if entity_id in self._manual_override_entities:
                self._logger.debug(
                    "Reconcile: %s in manual override — skipping resend", entity_id
                )
                continue

            # 3. Skip non-safety targets when automatic control is off.  Safety
            # targets (force override, weather) are still resent because they
            # were placed via apply_position(is_safety=True) and have
            # is_safety=True — covers must reach a safe position regardless of
            # the automatic control toggle.
            if not self._auto_control_enabled and not s.is_safety:
                self._logger.debug(
                    "Reconcile: %s skipped — automatic control off", entity_id
                )
                continue

            # 4. Skip targets outside the operational time window unless they
            # are licensed to act out there. Prevents stale daytime targets from
            # being resent overnight. Two licences, and the OR between them is
            # ``axis_constraints.may_act_outside_clock_window`` — the same rule
            # the coordinator's three dispatch guards consume, reached here
            # through ``PerEntityState.acts_outside_clock_window`` because by now
            # the result that produced the booking is long gone:
            #   * ``is_safety`` — force override, weather.
            #   * ``outside_window_constraint`` — an opted-in Custom Position
            #     slot's min/max bound that was admitted when this target was
            #     booked (#943 item B).
            # The end-of-window return-to-default carries NEITHER licence on an
            # ordinary night, and that is the point: safety-tagging that send
            # lets reconciliation resurrect it hours later once a manual
            # override expires (issues #215/#216). It gets there by passing
            # ``force=False`` and no ``is_safety``, not by suppressing anything
            # — ``_build_position_context`` derives ``outside_window_constraint``
            # from the LIVE pipeline result rather than from its caller, so on a
            # cycle the registry actually admitted, both night broadcasts
            # (``_on_window_closed`` and the sunset seam) do book with it set.
            # That is consistent rather than a leak: the constraint really is
            # live, the bound really did clamp the number being sent, and
            # resending it overnight is what the opt-in asked for. It ends when
            # the next closed-clock cycle finds nothing admitted and calls
            # ``clear_outside_window_targets``. A result outlives its cycle —
            # ``_pipeline_result`` still says "admitted" between the clock
            # reopening and ``_on_window_open``'s refresh landing — but a stale
            # licence is inert while ``_in_time_window`` is True, and the first
            # closed-clock cycle after it either re-earns or clears it, so
            # nothing here reads it wrong.
            if not self._in_time_window and not s.acts_outside_clock_window:
                self._logger.debug(
                    "Reconcile: %s skipped — outside time window", entity_id
                )
                continue

            # 5. Skip entities that are actively moving — HA's reported position
            # can lag the physical position during a transit, so a retry sent
            # now would race the in-flight command and produce a double-move.
            # The cover will emit another state-change event when it stops;
            # that tick runs the full reconciliation path.
            if self.is_cover_in_transit(entity_id):
                cover_state = getattr(
                    self._hass.states.get(entity_id), "state", "unknown"
                )
                self._logger.debug(
                    "Reconcile: %s in transit (state=%s) — skipping resend",
                    entity_id,
                    cover_state,
                )
                if self._event_buffer is not None:
                    self._event_buffer.record(
                        {
                            "ts": dt.datetime.now(dt.UTC).isoformat(),
                            "event": "reconcile_skipped_in_transit",
                            "entity_id": entity_id,
                            "target_position": target,
                            "cover_state": cover_state,
                        }
                    )
                continue

            # 6. Read actual position
            actual = self._get_current_position(entity_id)
            if actual is None:
                self._logger.debug(
                    "Reconcile: cannot read position for %s, skipping", entity_id
                )
                continue

            # 7. Check match
            if self._at_target(actual, target):
                s.retry_count = 0
                self._logger.debug(
                    "Reconcile: %s at target (actual=%s target=%s)",
                    entity_id,
                    actual,
                    target,
                )
                continue

            # 8. Mismatch. Unless position matching is enabled, never resend
            #    (issue #591): the cover is commanded once and left where it
            #    lands; a settled landing-delta surfaces as a manual override
            #    via the position-delta detector instead of a retry. Step 1's
            #    wait_for_target timeout-clear above still runs, so the detector
            #    stays reachable.
            if not self._enable_position_matching:
                self._logger.debug(
                    "Reconcile: %s off target (actual=%s target=%s) — position "
                    "matching disabled, leaving cover where it landed",
                    entity_id,
                    actual,
                    target,
                )
                continue

            # Otherwise retry up to max_retries.
            if s.retry_count >= self._max_retries:
                if not s.gave_up:
                    # Log warning exactly once; subsequent ticks are silent
                    self._logger.warning(
                        "Reconcile: max retries (%d) exceeded for %s "
                        "(actual=%s target=%s) — giving up until next target change",
                        self._max_retries,
                        entity_id,
                        actual,
                        target,
                    )
                    if self._event_buffer is not None:
                        self._event_buffer.record(
                            {
                                "ts": dt.datetime.now(dt.UTC).isoformat(),
                                "event": "reconcile_gave_up",
                                "entity_id": entity_id,
                                "actual_position": actual,
                                "target_position": target,
                                "max_retries": self._max_retries,
                            }
                        )
                    s.gave_up = True
                else:
                    self._logger.debug(
                        "Reconcile: %s still off target (actual=%s target=%s), max retries reached",
                        entity_id,
                        actual,
                        target,
                    )
                continue

            # 9. Physically-coupled entities: a resend is still a position
            # command, so it obeys the same clearance the dispatch path does —
            # a Model C day/night middle rail must not be driven while its
            # bottom rail is stacked above the target (issue #1115). Ordering
            # alone cannot fix this: the loop does not wait for the bottom
            # rail's resend to ARRIVE before issuing the middle rail's.
            # Cover-type-agnostic — the policy answers, this loop never
            # inspects the cover type. Asked before the retry is counted so a
            # withheld resend does not burn one of the pass's attempts; the
            # policy latches it and the next pass re-attempts.
            #
            # ``wait=False``: this pass IS the retry loop. Its clearance budget
            # would otherwise be the reconciliation interval itself, and HA
            # re-arms the interval listener before dispatching each fire as its
            # own background task — so a pass blocked on a pinned rail is still
            # running when the next one starts, and the two mutate the same
            # per-entity state (issue #1115). One reading, withhold, re-ask in a
            # minute: identical eventual behaviour, no overlap.
            #
            # ``dispatch_token``: a resend re-states the number the ORIGINAL
            # dispatch put on the wire, so the policy is handed back that
            # dispatch's own stamp rather than being left to infer one from a
            # per-cycle view a later resolve may have restated. Without it a
            # single resolve-then-skip cycle — routine under the default 2 %/2 min
            # delta gates — flips the verdict either way: withholding a rail
            # nothing will ever re-target, or resending into a rail that is
            # physically blocked (issue #1115).
            #
            # Target and stamp are read HERE, together, rather than the target
            # coming from the pass-start snapshot. ``recorded`` was taken before
            # the loop ran, and the loop awaits — this gate, and every earlier
            # entity's own resend. A concurrent ``apply_position`` landing in one
            # of those windows re-books this entity, and pairing the snapshot's
            # target with a stamp read now describes one number with another's
            # frame; ``_prepare_service_call`` would then persist that mismatched
            # pair as the record the NEXT pass gates against. One read, one pair,
            # carried through the gate and back into the booking below. Which
            # entities the pass acts on is still the snapshot's call — only the
            # value going back on the wire moves.
            resend_target = s.target
            resend_token = s.dispatch_token
            # The safety verdict travels with the pair for the same reason the
            # stamp does: a resend RESTATES the record rather than making a new
            # decision, and ``_prepare_service_call`` rewrites ``is_safety``
            # unconditionally on every booking. Left to its default, the first
            # resend of a safety target would clear the very flag that steps 3/4
            # just used to authorise it, and the next pass would skip it with
            # auto_control off or outside the window (issue #1134).
            resend_is_safety = s.is_safety
            # Same reasoning, same read, for the outside-window licence (#943
            # item B): step 4 authorised this resend on it, and an unrestated
            # booking would revoke it on its own first retry.
            resend_outside_window = s.outside_window_constraint
            if resend_target is None:
                # Cleared out from under the pass (time-window close, reload).
                # There is no longer a target to restate.
                self._logger.debug(
                    "Reconcile: %s target cleared mid-pass — skipping resend",
                    entity_id,
                )
                continue
            if not await self._policy.await_dispatch_clearance(
                entity_id,
                position=resend_target,
                reason="reconcile",
                wait=False,
                dispatch_token=resend_token,
            ):
                self._logger.debug(
                    "Reconcile: %s withheld by the cover-type policy — a coupled "
                    "entity has not cleared the target yet",
                    entity_id,
                )
                continue

            # 10. The command queue (issue #1189). Unlike the clearance gate
            # above, this is NOT a refusal to wait — a resend takes its turn and
            # sits out the spacing like any other transmission, which is what
            # lets one pass reconcile every off-target cover it owns instead of
            # only the first. What is bounded is the pass, not the entity: each
            # resend may spend what is left of ``queue_deadline``, so N covers
            # cost N gaps in total and the pass still finishes inside its own
            # interval.
            #
            # Asked before the acquisition purely to avoid entering a wait the
            # pass cannot pay for. It is not what protects the retry counter —
            # that is the ``_execute_command`` return below, which reports what
            # actually happened rather than what this reading predicted.
            wait_allowance = self._resend_wait_allowance(queue_deadline)
            if self._resend_stands_down(entity_id, budget=wait_allowance):
                self._logger.debug(
                    "Reconcile: %s stood down for the command queue — its turn "
                    "costs more than the %.1fs this pass has left to spend",
                    entity_id,
                    wait_allowance,
                )
                if self._event_buffer is not None:
                    self._event_buffer.record(
                        {
                            "ts": dt.datetime.now(dt.UTC).isoformat(),
                            "event": "reconcile_queue_stood_down",
                            "entity_id": entity_id,
                            "actual_position": actual,
                            "target_position": resend_target,
                            "queue_wait_allowance": round(wait_allowance, 3),
                            "queue_projected_wait": (
                                round(self._queue.projected_wait_seconds(), 3)
                                if self._queue is not None
                                else 0.0
                            ),
                        }
                    )
                continue

            # Counted AFTER the fact, on what the resend reports. It has to be:
            # the acquisition suspends, so no reading taken before it can promise
            # the frame goes out, and a stand-down that burned an attempt would
            # reach ``gave_up`` and warn "max retries exceeded" about a cover
            # that was never resent. Every outcome except a queue withhold counts
            # — including a dry run, which would otherwise never give up.
            if not await self._execute_command(
                entity_id,
                resend_target,
                dispatch_token=resend_token,
                is_safety=resend_is_safety,
                outside_window_constraint=resend_outside_window,
                queue_budget=wait_allowance,
            ):
                self._logger.debug(
                    "Reconcile: %s withheld by the command queue after waiting "
                    "— no retry counted",
                    entity_id,
                )
                continue

            s.retry_count += 1
            self._logger.debug(
                "Reconcile: %s missed target (actual=%s target=%s) — retry %d/%d",
                entity_id,
                actual,
                resend_target,
                s.retry_count,
                self._max_retries,
            )

    # ------------------------------------------------------------------ #
    # Diagnostic helpers
    # ------------------------------------------------------------------ #

    def get_diagnostics(self, entity_id: str) -> dict[str, Any]:
        """Return per-entity positioning diagnostics for sensor display.

        Args:
            entity_id: Cover entity ID

        Returns:
            Dict with target, actual, at_target, retry_count,
            last_reconcile_time, wait_for_target.

        """
        actual = self._get_current_position(entity_id)
        s = self._get(entity_id)
        target = s.target
        at_target = (
            target is not None
            and actual is not None
            and self._at_target(actual, target)
        )
        return {
            "target": target,
            "actual": actual,
            "at_target": at_target,
            "retry_count": s.retry_count,
            "last_reconcile_time": (
                s.last_reconcile_at.isoformat() if s.last_reconcile_at else None
            ),
            "wait_for_target": s.waiting,
        }

    def record_preempted_skip(
        self,
        entity_id: str,
        position: int,
        *,
        trigger: str,
        winner_name: str,
    ) -> None:
        """Record a user move preempted by a higher-priority pipeline handler.

        Surfaces a "preempted_by_handler" skip in ``last_skipped_action`` so
        the existing Skipped Action diagnostic sensor labels the reason
        (e.g. "Proxy managed to 30 preempted by weather override"). Used by
        :meth:`Coordinator.async_apply_user_position` when the proxy cover
        or ``set_position`` service is overruled by force_override / weather
        / a custom-position slot with priority > 80.
        """
        current_position = self._get_current_position(entity_id)
        self._diag.record_skipped_action(
            entity_id,
            "preempted_by_handler",
            position,
            trigger=trigger,
            current_position=current_position,
            inverse_state=False,
            extras={"winner": winner_name},
        )
        self._diag.record_skip_event(
            entity_id,
            "preempted_by_handler",
            position,
            trigger=trigger,
            inverse_state=False,
            current_position=current_position,
            extras={"winner": winner_name},
        )

    def record_skipped_action(
        self,
        entity: str,
        reason: str,
        state: int,
        *,
        trigger: str = "",
        current_position: int | None = None,
        inverse_state: bool = False,
        extras: dict | None = None,
    ) -> None:
        """Record a skipped cover action for diagnostic tracking.

        Kept as a public method so the coordinator can still record skips that
        happen before apply_position is reached (e.g. outside time window checks
        done at a higher level).

        Args:
            entity: Cover entity ID.
            reason: Machine-readable skip reason code.
            state: Calculated target position that was skipped.
            trigger: Source that triggered the positioning attempt
                (e.g. "solar", "startup", "sunset").  Empty string when unknown.
            current_position: Actual cover position at skip time, or None if unknown.
            inverse_state: Whether inverse-state mapping was in effect.
            extras: Optional dict of reason-specific context fields (e.g.
                position_delta, elapsed_minutes) merged into the record.

        """
        self._diag.record_skipped_action(
            entity,
            reason,
            state,
            trigger=trigger,
            current_position=current_position,
            inverse_state=inverse_state,
            extras=extras,
        )

    # ------------------------------------------------------------------ #
    # Internal helpers
    # ------------------------------------------------------------------ #

    def _elapsed_minutes(self, entity_id: str) -> float | None:
        """Return minutes elapsed since last command to entity_id, or None."""
        return gates.elapsed_minutes(get_last_updated(entity_id, self._hass))

    def _record_safety_verdict(
        self, entity_id: str, context: PositionContext, routed_target: int
    ) -> None:
        """Record THIS cycle's safety verdict on a skip that dispatches nothing.

        ``PerEntityState.is_safety`` is a verdict ABOUT the booked number — see
        the field for what it means and who reads it. ``_prepare_service_call``
        writes it on every real dispatch. The three hysteresis gates in
        ``apply_position`` that return without dispatching (``same_position``,
        ``delta_too_small``, ``time_delta_too_small``) write it through here
        instead, because a skipped cycle still reached a verdict, and a verdict
        nobody records is the previous cycle's, indefinitely.

        The two directions are NOT symmetrical, so this write is not either:

        * REVOKING is unconditional, and goes through ``_revoke_safety_verdict``
          — the one write every revoke site in the class shares, kill switch
          and #1311 nightly sweep included. It only takes away a licence to act
          outside ``clear_non_safety_targets()`` and reconciliation steps 3/4,
          which is safe on any number — booked, foreign, or absent. Withholding
          it IS issue #1165: a safety dispatch books 60, the cover comes to
          rest short of it (nothing chases it — position matching is off by
          default), and every later cycle skips with the booking withheld
          (#1158). A gated revoke then never fires again — 60 stays protected
          forever, survives every sweep, and is re-driven at night with
          automatic control off the moment the user enables position matching.
        * GRANTING requires the booked target to BE ``routed_target``, because
          a licence must attach to the number the safety decision was actually
          about. Without that equality a solar-booked 60 the cover missed, plus
          a safety cycle that skips on some other number, would mark 60
          safety-protected — #1165's own defect with the polarity reversed,
          protecting and re-driving a number no safety handler asked for.
          ``routed_target`` is a plain ``int``, never None, so the same
          equality also declines to grant on a row with NOTHING booked; that is
          deliberate, for the inheritance reason listed on the field.

        Neither direction may ride inside a booking's value-change guard. Such
        a guard is correct for ``dispatch_token`` — the stamp describes the
        booking — but it suppresses the write on exactly the cycles that
        re-confirm an unchanged target, which is where a verdict freezes.

        At the two delta gates the GRANT half is currently unreachable: every
        ``PositionContext`` producer that sets ``is_safety`` also sets
        ``force``, and those gates run only under ``not force``. They are still
        routed through this one rule rather than a revoke-only variant, so the
        three sites cannot drift and the grant does not have to be re-argued if
        that coupling is ever relaxed.

        ``self.state()`` inserts a row, which is correct for a write on an
        entity ACP is actively commanding; the non-inserting ``_get``
        discipline is scoped to read-only predicates (``is_target_unreached``).

        Args:
            entity_id: The cover this cycle is commanding.
            context: This cycle's position context; ``is_safety`` is the
                verdict being recorded.
            routed_target: The number this cycle's routing settled on
                (``ServiceCallPlan.routed_target``). A grant only lands when
                that is also what is booked.

        """
        if not context.is_safety:
            self._revoke_safety_verdict(entity_id)
        elif self.get_target(entity_id) == routed_target:
            self.state(entity_id).is_safety = True

    def _skip(
        self,
        entity_id: str,
        reason: str,
        position: int,
        *,
        trigger: str = "",
        inverse_state: bool = False,
        current_position: int | None = None,
        extras: dict | None = None,
    ) -> tuple[str, str]:
        """Record and return a skip result.

        Args:
            entity_id: Cover entity that was skipped.
            reason: Machine-readable skip reason code.
            position: Calculated target position that would have been sent.
            trigger: Source that triggered the positioning attempt.
            inverse_state: Whether inverse-state mapping was in effect.
            current_position: Actual cover position at skip time.
            extras: Reason-specific diagnostic fields merged into the record.

        """
        self._logger.debug(
            "Skipped %s → %s%% (%s) [trigger=%s]", entity_id, position, reason, trigger
        )
        self._diag.record_skipped_action(
            entity_id,
            reason,
            position,
            trigger=trigger,
            current_position=current_position,
            inverse_state=inverse_state,
            extras=extras,
        )
        self._diag.record_skip_event(
            entity_id,
            reason,
            position,
            trigger=trigger,
            inverse_state=inverse_state,
            current_position=current_position,
            extras=extras,
        )
        return "skipped", reason

    def _prepare_service_call(
        self,
        entity: str,
        state: int,
        inverse_state: bool = False,  # noqa: FBT001 — kept for signature clarity
        caps: dict[str, bool] | None = None,
        reset_retries: bool = True,
        is_safety: bool = False,
        outside_window_constraint: bool = False,
        use_my_position: bool = False,  # noqa: FBT001
        plan: ServiceCallPlan | None = None,
        dispatch_token: Any = None,
    ) -> tuple[str | None, dict | None, bool]:
        """Build the HA service call for this cover/state.

        Updates ``wait_for_target``, ``target_call``, ``_sent_at``, and
        starts the command grace period.

        Args:
            entity: Cover entity ID
            state: Target position (0-100)
            inverse_state: Whether inverse state is applied (for tracking)
            caps: Pre-fetched capabilities dict; fetched internally if None
            reset_retries: If True (default), clears retry count and gave_up flag
                for this entity when a new target is recorded. Pass False from
                ``_execute_command`` so reconciliation retries do not reset the
                counter they themselves manage.
            is_safety: Whether the target being booked is protected by a safety
                override (force override, weather handler). Written straight
                onto ``PerEntityState.is_safety``, which
                ``run_reconciliation_pass`` steps 3/4 read to decide whether to
                resend with automatic control off or outside the time window.
                ``apply_position`` passes THIS cycle's verdict;
                ``_execute_command`` passes the flag its caller read alongside
                the target it is restating, because a resend re-states the
                record rather than making a new verdict (issue #1134).
            outside_window_constraint: Whether the target being booked was
                admitted by an opted-in Custom Position slot's min/max
                constraint outside the user's clock window (issue #943 item B).
                THE single writer of ``PerEntityState.outside_window_constraint``
                — reconciliation step 4 reads it to decide whether to resend
                overnight. Restated on a resend for exactly the reason
                ``is_safety`` is: a resend puts the same number back on the wire
                and makes no new verdict, and leaving it at the default would
                un-licence the very target that authorised the resend (#1134's
                shape).
            use_my_position: If True and the cover lacks set_cover_position,
                send cover.stop_cover to trigger the hardware My preset instead
                of falling back to open/close threshold routing.
            plan: Pre-computed routing plan for this ``(entity, state, caps,
                use_my_position)`` combination — e.g. ``apply_position``'s
                gate-level ``_plan``. Reused as-is when given instead of
                calling ``route_service_call`` again (issue #1095 audit
                finding 5). Caller must guarantee no HA state change (no
                ``await``) occurred between building `plan` and this call,
                or the reused plan may not reflect current capabilities.
                Recomputed internally when omitted, preserving the original
                call contract for every other caller (e.g.
                ``_execute_command``).
            dispatch_token: Opaque cover-type-policy stamp describing the
                dispatch that produced ``state``, recorded alongside the booked
                target so a later resend can hand it back to the policy that
                minted it (issue #1115). ``apply_position`` passes the stamp it
                took for THIS dispatch; ``_execute_command`` passes the one its
                caller read alongside the target it is restating, because a
                resend puts the same number back on the wire and therefore
                speaks the same dispatch. Never interpreted here.

        Returns:
            (service_name, service_data, supports_position).
            (None, None, False) if cover is not capable.

        """
        if caps is None:
            caps = self.get_cover_capabilities(entity)

        if plan is None:
            # Pick the axis the policy targets by default for this entity.
            # Single-axis policies (blind/awning/tilt) always return the
            # same axis; venetian returns its position axis here — its tilt
            # axis is dispatched separately through ``after_position_command``
            # and the DualAxisSequencer.
            axis = self._policy.select_default_axis(caps)
            plan = route_service_call(
                entity,
                state,
                caps,
                axis=axis,
                use_my_position=use_my_position,
                open_close_threshold=self._open_close_threshold,
                endpoint_use_open_close=self._endpoint_use_open_close,
            )

        self._logger.debug(
            "Prepare service call: %s supports_position=%s caps=%s",
            entity,
            plan.supports_position,
            caps,
        )

        if plan.service is None:
            self._logger.warning(
                "Cover %s does not support both open and close. Skipping.", entity
            )
            return None, None, False

        if plan.service == "stop_cover":
            self._logger.debug(
                "My-position routing: stop_cover → %s (My = %d%%)", entity, state
            )
        elif plan.service in ("open_cover", "close_cover"):
            self._logger.debug(
                "Open/close control: state=%s threshold=%s service=%s",
                state,
                self._open_close_threshold,
                plan.service,
            )

        # State mutation: record the outbound command so reconciliation, manual
        # override detection, and the grace-period manager all see the same
        # target/timestamp.
        now = dt.datetime.now(dt.UTC)
        # Synthetic travel direction (open/close-only covers): compute BEFORE the
        # target is overwritten, from the cover's current raw position vs the
        # routed target. Uses the command-gate read (no assumed fallback) so the
        # comparison stays in the raw display frame.
        prior_position = self._read_position_with_capabilities(entity, caps)
        # Origin for the travel ramp. Captured HERE, before
        # ``_record_assumed_if_blind`` below overwrites the assumed store with
        # THIS command's target — read afterwards it would report the
        # destination as the starting point and every no-feedback cover would
        # ramp from nowhere. The assumed fallback is what makes a manual travel
        # time useful at all: on an open/close-only cover the live read is None,
        # so without it the covers that most need a ramp would never get one.
        travel_origin = (
            prior_position
            if prior_position is not None
            else self.get_assumed_position(entity)
        )
        s = self.state(entity)
        # The booking chokepoint: the target and the dispatch provenance that
        # explains it are recorded by the same call, so a resend can never be
        # gated against a dispatch that did not produce it (issue #1115).
        self.set_target(entity, plan.routed_target, dispatch_token=dispatch_token)
        self._set_transit_direction_if_blind(
            entity, plan.routed_target, prior_position, caps
        )
        # Issue #888: this is the single chokepoint every dispatched command
        # (apply_position + reconciliation) flows through, so refresh the
        # display-only assumed position here. Open/close-only covers with no
        # native feedback (Somfy RTS) stash the routed target so the card shows
        # where ACP drove them; position-capable covers clear any stale assumed
        # value (dedupes clear-on-native-command). It only writes/clears the
        # assumed store — never read by the gates, which already ran — so §3b
        # holds. Runs before the dry-run early return so a dry-run cycle keeps
        # the display honest too.
        self._record_assumed_if_blind(entity, plan.routed_target, caps)
        # Same chokepoint, same window, same clear (``_clear_waiting``) as the
        # synthetic direction recorded just above — this adds the "how far along"
        # the direction alone cannot express.
        self._record_travel_plan(
            entity,
            routed_target=plan.routed_target,
            from_position=travel_origin,
            started_at=now,
            caps=caps,
        )
        s.waiting = True
        s.sent_at = now
        # Dispatch origin for the unreacted-command guard (issue #1139) — the
        # same ``prior_position`` read above (before ``set_target``
        # overwrote it), stamped in the same statement group as ``sent_at``
        # above, so the two agree for every dispatch through this
        # chokepoint. Two other call sites write ``sent_at`` without
        # restamping this field: ``stop_in_flight`` (~:1163) also clears
        # ``waiting``, which gates the entire ``StateClassifier`` block that
        # reads ``position_at_send``, so a stale value there is inert until
        # ``waiting`` is set again. ``begin_transit`` (~:769) is the one
        # writer that re-arms ``waiting`` without restamping this field — but
        # it does write a fresh ``sent_at``, and the classifier's
        # unreacted-command arm is bounded against that same clock
        # (``transit_elapsed_without_progress``), so a stale
        # ``position_at_send`` there can defer detection by at most
        # ``transit_timeout``, never indefinitely. See
        # ``PerEntityState.position_at_send``.
        s.position_at_send = prior_position
        s.last_progress_at = None
        if reset_retries:
            s.retry_count = 0  # New target resets retry count
            s.gave_up = False  # Allow warnings again for new target
        # Track whether this target was set by a safety override so
        # reconciliation knows whether to resend it when auto_control is off.
        s.is_safety = is_safety
        # The narrower, separate licence: whether this target was admitted by an
        # opted-in constraint outside the clock window (#943 item B). Written
        # here and nowhere else, beside — never onto — the safety verdict.
        s.outside_window_constraint = outside_window_constraint
        self._grace_mgr.start_command_grace_period(entity)
        if self._on_command_sent is not None:
            self._on_command_sent(entity)

        return plan.service, plan.service_data, plan.supports_position

    async def _execute_command(
        self,
        entity_id: str,
        target: int,
        *,
        dispatch_token: Any = None,
        is_safety: bool = False,
        outside_window_constraint: bool = False,
        queue_budget: float = COMMAND_QUEUE_MAX_WAIT_SECONDS,
    ) -> bool:
        """Send command directly, bypassing gate checks (reconciliation use only).

        Returns whether this call consumed an ATTEMPT — True for every outcome
        that reached the send decision (including a dry run and a service call
        that raised), False only when the command queue withheld the resend
        before anything was booked. ``run_reconciliation_pass`` counts its retry
        on that answer rather than on a prediction made before the acquisition,
        because the acquisition suspends: no reading taken beforehand can promise
        the frame goes out, and an attempt burned by a withheld resend reaches
        ``gave_up`` and warns "max retries exceeded" about a cover that was never
        resent.

        Does NOT reset the retry count — the caller
        (``run_reconciliation_pass``) owns that.

        ``dispatch_token`` is the provenance of ``target``: a resend re-books the
        SAME number, so the original dispatch's stamp travels forward instead of
        the number being re-stamped with whatever the policy's per-cycle view
        says now (issue #1115). It is supplied by the caller rather than re-read
        here so that the target and the stamp explaining it come from a single
        read — re-reading the record would let a re-booking that landed during
        the caller's clearance await pair this target with another number's
        frame. A caller with no dispatch behind ``target`` leaves it ``None``.

        ``is_safety`` is handled the same way, and for the same reason: a resend
        RESTATES the record rather than reaching a new verdict, so the flag comes
        from the caller's single read alongside ``target`` rather than being
        re-read here. ``_prepare_service_call`` rewrites
        ``PerEntityState.is_safety`` unconditionally on every booking, so leaving
        this at its default cleared the very flag ``run_reconciliation_pass``
        steps 3/4 had just used to authorise the resend — a safety target
        un-protected itself on its own first retry (issue #1134). It stays a
        caller-passed keyword rather than an internal ``self.state()`` read so
        the second caller, ``TravelCalibrationManager``, is byte-identical: a
        calibration sweep must never invent or preserve a safety target.

        ``outside_window_constraint`` (issue #943 item B) is handled the same
        way and for the same reason — step 4 authorised this resend on it, and a
        booking that dropped it would revoke the licence on the first retry.
        Calibration likewise never invents one.

        ``use_my_position`` is NOT passed by callers — it is DERIVED here from
        the booked number via :func:`is_my_preset_target`, against capabilities
        read on the far side of the queue wait. There is no recorded My flag to
        restate (``send_my_position`` books its percent without ever entering
        ``_prepare_service_call``), and defaulting it to ``False`` dropped the
        resend past the My branch onto the open/close threshold: a My of 10
        went back out as ``close_cover``, slamming the cover shut, and rebooked
        the user's target as 0 (issue #1134). Calibration is unaffected — it
        only ever drives the 0/100 endpoints, where the predicate is False.

        NB: callers are responsible for entity-loaded-ness. Reconciliation only
        runs for entities that already passed the cover_unavailable gate in
        ``apply_position`` (issue #342), so no duplicate gate is needed here.

        A resend is a transmission like any other, so it takes its turn on the
        command queue too (issue #1189) — through the SAME acquire/release pair
        ``apply_position`` uses, and ahead of ``_prepare_service_call`` for the
        same reason: that call books ``sent_at`` and the grace window, both of
        which must clock from the real transmit time.

        It acquires as a ``resend``, which differs from a live dispatch in one
        respect: it yields to a live dispatch already WAITING on this entity
        instead of evicting it, because the number it re-books is by definition
        the older one. It otherwise queues and waits like any transmission —
        ``queue_budget`` is what bounds it, and the caller sizes that from what
        is left of the pass's own allowance so N resends cost N gaps in total
        rather than N full clearance budgets.
        """
        proceed, grant = await self._acquire_queue_slot(
            entity_id, head_of_line=False, resend=True, budget=queue_budget
        )
        if not proceed:
            # Either a live dispatch for this entity carries a fresher target,
            # or the turn costs more than the caller's remaining allowance.
            # Nothing was booked, so nothing has to be unwound — and the caller
            # counts no attempt against this entity.
            return False
        # Everything from the grant to the service call runs INSIDE the queue
        # slot, and the single ``finally`` below hands it back on EVERY path out
        # — the early returns, an exception, and a task cancellation alike. The
        # same invariant ``apply_position`` states at its own acquisition: a
        # missed release strands the slot until this entity happens to dispatch
        # again, at which point every other member burns its whole budget before
        # transmitting — unspaced and simultaneous, the exact collision #1189
        # prevents. Nothing may be hoisted above the ``try``.
        transmitted = False
        try:
            # Capabilities are read on the FAR side of the acquisition, for the
            # same reason ``apply_position`` re-derives ``_caps_for_plan`` after
            # its own wait: the queue can hold a resend for tens of seconds
            # while unrelated covers transmit, which is ample time for this
            # entity to reload with different capabilities. Passing ``caps=`` on
            # to ``_prepare_service_call`` also removes a duplicate fetch.
            #
            # This read is a live raise site, which is why it sits under the
            # ``try`` rather than beside the acquisition: ``check_cover_features``
            # masks ``supported_features`` without guarding its type, so a cover
            # publishing a non-int raises here.
            #
            # ``_prepare_service_call`` derives the same axis again from the
            # same ``caps`` object when it routes. Left duplicated on purpose:
            # ``select_default_axis`` is a pure function of ``(policy, caps)``
            # and both calls are synchronous with no await between them, so the
            # second is provably the first — harmless by construction rather
            # than by contract. Threading an ``axis=`` keyword down instead
            # would trade that for a tenth parameter carrying a NEW silent
            # invariant ("must be ``select_default_axis`` of the ``caps`` you
            # also passed"), on the one function whose ``plan=`` contract this
            # call site already had to be designed around. A mismatched pair
            # would route on one axis and derive ``use_my_position`` from
            # another, and nothing would say so.
            caps = self.get_cover_capabilities(entity_id)
            axis = self._policy.select_default_axis(caps)
            service, service_data, _ = self._prepare_service_call(
                entity_id,
                target,
                caps=caps,
                reset_retries=False,
                is_safety=is_safety,
                outside_window_constraint=outside_window_constraint,
                use_my_position=is_my_preset_target(caps, axis, target),
                dispatch_token=dispatch_token,
            )
            if service is None:
                return True
            if self._dry_run:
                self._logger.info(
                    "[dry_run] reconciliation would send cover.%s %s → %s%%",
                    service,
                    entity_id,
                    target,
                )
                return True
            ctx = Context()
            self._position_context_tracker.record(ctx.id)
            transmitted = True
            try:
                await self._hass.services.async_call(
                    COVER_DOMAIN, service, service_data, context=ctx
                )
            except HomeAssistantError as err:
                self._logger.warning(
                    "Reconciliation service call %s.%s failed for %s: %s",
                    COVER_DOMAIN,
                    service,
                    entity_id,
                    err,
                )
        finally:
            self._release_queue_slot(grant, transmitted=transmitted)
        return True

    def _track_action(
        self,
        entity: str,
        service: str,
        state: int,
        supports_position: bool,
        inverse_state: bool = False,
        *,
        force: bool = False,
        is_safety: bool = False,
        trigger: str = "",
        auto_control_at_call: bool | None = None,
        manual_override_at_call: bool | None = None,
        in_time_window_at_call: bool | None = None,
        enabled_at_call: bool | None = None,
        pipeline_handler: str | None = None,
        pipeline_control_method: str | None = None,
        pipeline_bypass_auto_control: bool | None = None,
        decision_trace_at_call: list | None = None,
        gates_evaluated: dict | None = None,
        queue_grant: QueueGrant | None = None,
    ) -> None:
        """Update last_cover_action diagnostic dict and record to event buffer."""
        self._diag.record_action(
            entity,
            service,
            state,
            supports_position,
            threshold_used=(
                self._open_close_threshold if not supports_position else None
            ),
            recorded_target=self._get(entity).target,
            inverse_state=inverse_state,
            force=force,
            is_safety=is_safety,
            trigger=trigger,
            auto_control_at_call=auto_control_at_call,
            manual_override_at_call=manual_override_at_call,
            in_time_window_at_call=in_time_window_at_call,
            enabled_at_call=enabled_at_call,
            pipeline_handler=pipeline_handler,
            pipeline_control_method=pipeline_control_method,
            pipeline_bypass_auto_control=pipeline_bypass_auto_control,
            decision_trace_at_call=decision_trace_at_call,
            gates_evaluated=gates_evaluated,
            queue_fields=self._queue_diagnostic_fields(queue_grant),
        )
