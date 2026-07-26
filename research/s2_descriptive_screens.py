"""Frozen S2 descriptive screens for H-009, H-010, and H-001.

The public functions in this module implement the analysis functions consumed
by ``engine.pipeline.screen``.  Tick bytes are available only through
``ScreenContext.tick_frames()``, which is manifest-bound and holdout-gated by
the engine before this module is called.

All tick reduction is performed with Polars.  UTC-to-market-time conversion is
performed exclusively through ``engine.clock`` and its timebase helpers.
Nothing in this module creates orders, positions, fills, or strategy signals.
"""

from __future__ import annotations

from bisect import bisect_right
from copy import deepcopy
from datetime import date
from typing import Any

import polars as pl

from engine.clock import load_symbol_clock
from engine.clock.timebase import utc_ms_to_dt

_MID_BAR_SCHEMA = {
    "bar_close_ts_utc_ms": pl.Int64,
    "high_mid2_ticks": pl.Int64,
    "low_mid2_ticks": pl.Int64,
    "close_mid2_ticks": pl.Int64,
    "spread_ticks": pl.Int64,
}

_BREAKOUT_SCHEMA = {
    "cohort": pl.String,
    "value": pl.Float64,
    "event_ts_utc_ms": pl.Int64,
    "market_date": pl.String,
    "window": pl.String,
    "direction": pl.Int8,
    "boundary_mid2_ticks": pl.Int64,
    "close_mid2_ticks": pl.Int64,
    "spread_ticks": pl.Int64,
    "segment": pl.String,
}

_H001_SCHEMA = {
    "cohort": pl.String,
    "value": pl.Float64,
    "event_ts_utc_ms": pl.Int64,
    "market_date": pl.String,
    "window": pl.String,
    "direction": pl.Int8,
    "first_half_value": pl.Float64,
    "second_half_value": pl.Float64,
    "segment": pl.String,
}

_H009_PARAMS = {
    "hypothesis_id": "H-009",
    "market_tz": "America/New_York",
    "tick_size": 0.01,
    "lookback_bars": 12,
    "minimum_breakout_ticks": 1,
    "failure_horizon_bars": 6,
    "windows": [
        {
            "name": "pre_maintenance_treatment",
            "cohort": "treatment",
            "start_minute": 16 * 60 + 30,
            "end_minute": 17 * 60,
        },
        {
            "name": "pre_maintenance_control",
            "cohort": "control",
            "start_minute": 15 * 60 + 30,
            "end_minute": 16 * 60,
        },
        {
            "name": "post_maintenance_treatment",
            "cohort": "treatment",
            "start_minute": 18 * 60,
            "end_minute": 18 * 60 + 30,
        },
        {
            "name": "post_maintenance_control",
            "cohort": "control",
            "start_minute": 19 * 60,
            "end_minute": 19 * 60 + 30,
        },
    ],
    "covid_liquidity": {"start": "2020-02-24", "end": "2020-05-31"},
    "primary_segments": ["pre_covid", "post_covid"],
    "frozen_s2_criteria": {
        "min_samples_per_group": 500,
        "direction": "positive",
        "max_p_value": 0.01,
        "n_permutations": 10000,
        "seed": 1009,
    },
}

_H010_PARAMS = {
    "hypothesis_id": "H-010",
    "market_tz": "Europe/London",
    "tick_size": 0.01,
    "lookback_bars": 16,
    "minimum_breakout_ticks": 1,
    "failure_horizon_bars": 4,
    "windows": [
        {
            "name": "liquidity_trough_treatment",
            "cohort": "treatment",
            "start_minute": 6 * 60,
            "end_minute": 8 * 60,
        },
        {
            "name": "london_open_control",
            "cohort": "control",
            "start_minute": 8 * 60,
            "end_minute": 10 * 60,
        },
    ],
    "covid_liquidity": {"start": "2020-02-24", "end": "2020-05-31"},
    "primary_segments": ["pre_covid", "post_covid"],
    "frozen_s2_criteria": {
        "min_samples_per_group": 500,
        "direction": "positive",
        "max_p_value": 0.01,
        "n_permutations": 10000,
        "seed": 1010,
    },
}

_H001_PARAMS = {
    "hypothesis_id": "H-001",
    "market_tz": "Europe/London",
    "tick_size": 0.01,
    "centers": [
        {"name": "control_1100", "cohort": "control", "minute": 11 * 60},
        {"name": "control_1300", "cohort": "control", "minute": 13 * 60},
        {"name": "lbma_pm_treatment", "cohort": "treatment", "minute": 15 * 60},
    ],
    "pressure_start_offset_minutes": -30,
    "pressure_end_offset_minutes": -15,
    "continuation_end_offset_minutes": 15,
    "lbma_electronic_start": "2015-03-20",
    "frozen_s2_criteria": {
        "min_samples_per_group": 1000,
        "direction": "positive",
        "max_p_value": 0.01,
        "n_permutations": 10000,
        "seed": 1001,
    },
}


def _assert_exact_params(params: dict, expected: dict) -> None:
    """Reject any unregistered parameter variant or omitted frozen field."""
    if params != expected:
        raise ValueError(
            "S2 screen_params do not exactly match the frozen analysis "
            "configuration; parameter variants require a new preregistration"
        )


def _empty_frame(schema: dict[str, pl.DataType]) -> pl.DataFrame:
    return pl.DataFrame(schema=schema)


def _build_mid_bars(ctx, *, timeframe_ms: int, tick_size: float) -> pl.DataFrame:
    """Reduce manifest-bound ticks to fixed UTC-aligned middle-price bars.

    Bid and ask are first quantized to registry tick units.  Their sum is
    ``2 * mid`` in integer tick units, preserving half-tick mid prices without
    floating-point comparisons.
    """
    if ctx.timeframe_ms != timeframe_ms:
        raise ValueError(
            f"ScreenConfig timeframe_ms={ctx.timeframe_ms} does not match "
            f"frozen timeframe_ms={timeframe_ms}"
        )
    if tick_size <= 0:
        raise ValueError("tick_size must be positive")

    frames: list[pl.DataFrame] = []
    previous_tick_ts: int | None = None
    for _, ticks in ctx.tick_frames():
        missing = {"ts_utc_ms", "bid", "ask"} - set(ticks.columns)
        if missing:
            raise ValueError(f"curated tick partition missing columns: {missing}")
        if ticks.is_empty():
            continue
        ts = ticks.get_column("ts_utc_ms")
        if not ts.is_sorted():
            raise ValueError("curated tick timestamps are not monotonic")
        first_ts = int(ts.item(0))
        last_ts = int(ts.item(-1))
        if previous_tick_ts is not None and first_ts < previous_tick_ts:
            raise ValueError("curated tick partitions are not chronological")
        previous_tick_ts = last_ts

        bid_ticks = (pl.col("bid") / tick_size).round(0).cast(pl.Int64)
        ask_ticks = (pl.col("ask") / tick_size).round(0).cast(pl.Int64)
        reduced = (
            ticks.select(
                (
                    pl.col("ts_utc_ms").cast(pl.Int64)
                    // timeframe_ms
                    * timeframe_ms
                    + timeframe_ms
                ).alias("bar_close_ts_utc_ms"),
                (bid_ticks + ask_ticks).alias("mid2_ticks"),
                (ask_ticks - bid_ticks).alias("spread_ticks"),
            )
            .group_by("bar_close_ts_utc_ms", maintain_order=True)
            .agg(
                pl.col("mid2_ticks").max().alias("high_mid2_ticks"),
                pl.col("mid2_ticks").min().alias("low_mid2_ticks"),
                pl.col("mid2_ticks").last().alias("close_mid2_ticks"),
                pl.col("spread_ticks").last().alias("spread_ticks"),
            )
            .select(list(_MID_BAR_SCHEMA))
        )
        if reduced.get_column("spread_ticks").min() < 0:
            raise ValueError("curated tick partition contains ask below bid")
        frames.append(reduced)

    if not frames:
        return _empty_frame(_MID_BAR_SCHEMA)
    bars = pl.concat(frames, how="vertical", rechunk=True)
    close_ts = bars.get_column("bar_close_ts_utc_ms")
    if not close_ts.is_sorted() or close_ts.n_unique() != bars.height:
        raise ValueError("constructed bar timestamps are not strictly increasing")
    return bars


def _market_timezone(symbol: str, tz_name: str):
    """Resolve a configured market timezone through ``engine.clock``."""
    clock = load_symbol_clock(symbol)
    configured = {clock.market_hours.tz.key: clock.market_hours.tz}
    configured.update({spec.tz.key: spec.tz for spec in clock.sessions.specs})
    try:
        return clock, configured[tz_name]
    except KeyError as exc:
        raise ValueError(
            f"{tz_name!r} is not configured by engine.clock for {symbol}"
        ) from exc


def _window_for_minute(minute: int, windows: list[dict]) -> dict | None:
    """Classify a bar close into a frozen ``(start, end]`` wall-time window."""
    for window in windows:
        if window["start_minute"] < minute <= window["end_minute"]:
            return window
    return None


def _covid_segment(market_date: date, block: dict) -> str:
    start = date.fromisoformat(block["start"])
    end = date.fromisoformat(block["end"])
    if market_date < start:
        return "pre_covid"
    if market_date <= end:
        return "covid_liquidity"
    return "post_covid"


def _breakout_observations(
    ctx,
    *,
    params: dict,
    timeframe_ms: int,
) -> tuple[pl.DataFrame, dict]:
    bars = _build_mid_bars(
        ctx, timeframe_ms=timeframe_ms, tick_size=params["tick_size"]
    )
    if bars.is_empty():
        return _empty_frame(_BREAKOUT_SCHEMA), {
            "all_segments": {},
            "primary_segment_checks": {},
            "quoted_spread_ticks_at_event": {},
        }

    lookback = params["lookback_bars"]
    breakout_distance_mid2 = params["minimum_breakout_ticks"] * 2
    candidates = (
        bars.with_columns(
            pl.col("high_mid2_ticks")
            .shift(1)
            .rolling_max(window_size=lookback, min_samples=lookback)
            .alias("prior_high_mid2_ticks"),
            pl.col("low_mid2_ticks")
            .shift(1)
            .rolling_min(window_size=lookback, min_samples=lookback)
            .alias("prior_low_mid2_ticks"),
        )
        .filter(
            (
                pl.col("close_mid2_ticks")
                >= pl.col("prior_high_mid2_ticks") + breakout_distance_mid2
            )
            | (
                pl.col("close_mid2_ticks")
                <= pl.col("prior_low_mid2_ticks") - breakout_distance_mid2
            )
        )
        .with_columns(
            pl.when(
                pl.col("close_mid2_ticks")
                >= pl.col("prior_high_mid2_ticks") + breakout_distance_mid2
            )
            .then(pl.lit(1, dtype=pl.Int8))
            .otherwise(pl.lit(-1, dtype=pl.Int8))
            .alias("direction"),
            pl.when(
                pl.col("close_mid2_ticks")
                >= pl.col("prior_high_mid2_ticks") + breakout_distance_mid2
            )
            .then(pl.col("prior_high_mid2_ticks"))
            .otherwise(pl.col("prior_low_mid2_ticks"))
            .alias("boundary_mid2_ticks"),
        )
    )

    clock, market_tz = _market_timezone(ctx.symbol, params["market_tz"])
    earliest: dict[tuple[str, str], dict[str, Any]] = {}
    for row in candidates.iter_rows(named=True):
        event_ts = int(row["bar_close_ts_utc_ms"])
        local = utc_ms_to_dt(event_ts).astimezone(market_tz)
        market_date = local.date()
        minute = local.hour * 60 + local.minute
        window = _window_for_minute(minute, params["windows"])
        if (
            window is None
            or market_date.weekday() >= 5
            or not clock.market_hours.is_open(event_ts - 1)
        ):
            continue
        key = (market_date.isoformat(), window["name"])
        if key not in earliest:
            earliest[key] = {
                **row,
                "market_date_obj": market_date,
                "window": window["name"],
                "cohort": window["cohort"],
            }

    bar_times = bars.get_column("bar_close_ts_utc_ms").to_list()
    bar_closes = bars.get_column("close_mid2_ticks").to_list()
    horizon_ms = params["failure_horizon_bars"] * timeframe_ms
    records: list[dict[str, Any]] = []
    for event in sorted(
        earliest.values(),
        key=lambda item: (item["bar_close_ts_utc_ms"], item["window"]),
    ):
        event_ts = int(event["bar_close_ts_utc_ms"])
        first = bisect_right(bar_times, event_ts)
        stop = bisect_right(bar_times, event_ts + horizon_ms)
        future_closes = bar_closes[first:stop]
        boundary = int(event["boundary_mid2_ticks"])
        direction = int(event["direction"])
        if direction == 1:
            failed = any(close < boundary for close in future_closes)
        else:
            failed = any(close > boundary for close in future_closes)
        market_date = event["market_date_obj"]
        records.append(
            {
                "cohort": event["cohort"],
                "value": float(failed),
                "event_ts_utc_ms": event_ts,
                "market_date": market_date.isoformat(),
                "window": event["window"],
                "direction": direction,
                "boundary_mid2_ticks": boundary,
                "close_mid2_ticks": int(event["close_mid2_ticks"]),
                "spread_ticks": int(event["spread_ticks"]),
                "segment": _covid_segment(
                    market_date, params["covid_liquidity"]
                ),
            }
        )

    all_events = (
        pl.DataFrame(records, schema=_BREAKOUT_SCHEMA)
        if records
        else _empty_frame(_BREAKOUT_SCHEMA)
    )
    primary = all_events.filter(
        pl.col("segment").is_in(params["primary_segments"])
    )
    metrics = {
        "all_segments": _cohort_segment_summary(all_events),
        "primary_segment_checks": _primary_segment_checks(
            primary,
            params["primary_segments"],
            params["frozen_s2_criteria"]["min_samples_per_group"],
        ),
        "quoted_spread_ticks_at_event": _spread_summary(all_events),
    }
    return primary, metrics


def _cohort_segment_summary(frame: pl.DataFrame) -> dict:
    out: dict[str, dict] = {}
    if frame.is_empty():
        return out
    for segment in sorted(frame.get_column("segment").unique().to_list()):
        out[segment] = {}
        subset = frame.filter(pl.col("segment") == segment)
        for cohort in ("treatment", "control"):
            values = subset.filter(pl.col("cohort") == cohort).get_column("value")
            out[segment][cohort] = {
                "n": values.len(),
                "mean": float(values.mean()) if values.len() else None,
            }
    return out


def _primary_segment_checks(
    frame: pl.DataFrame, required_segments: list[str], minimum: int
) -> dict:
    """Record the preregistered conjunctive segment checks in the artifact."""
    summary = _cohort_segment_summary(frame)
    out = {}
    for segment in required_segments:
        treatment = summary.get(segment, {}).get(
            "treatment", {"n": 0, "mean": None}
        )
        control = summary.get(segment, {}).get(
            "control", {"n": 0, "mean": None}
        )
        diff = (
            treatment["mean"] - control["mean"]
            if treatment["mean"] is not None and control["mean"] is not None
            else None
        )
        out[segment] = {
            "n_treatment": treatment["n"],
            "n_control": control["n"],
            "minimum_per_group": minimum,
            "enough_samples": (
                treatment["n"] >= minimum and control["n"] >= minimum
            ),
            "observed_diff": diff,
            "positive_direction": diff is not None and diff > 0,
        }
    return out


def _spread_summary(frame: pl.DataFrame) -> dict:
    out = {}
    if frame.is_empty():
        return out
    for segment in sorted(frame.get_column("segment").unique().to_list()):
        out[segment] = {}
        subset = frame.filter(pl.col("segment") == segment)
        for cohort in ("treatment", "control"):
            spread = subset.filter(pl.col("cohort") == cohort).get_column(
                "spread_ticks"
            )
            out[segment][cohort] = {
                "n": spread.len(),
                "mean": float(spread.mean()) if spread.len() else None,
                "median": float(spread.median()) if spread.len() else None,
            }
    return out


def h009_analysis(ctx, params: dict) -> tuple[pl.DataFrame, dict]:
    """H-009: maintenance-adjacent breakout-failure distribution."""
    _assert_exact_params(params, _H009_PARAMS)
    observations, metrics = _breakout_observations(
        ctx, params=params, timeframe_ms=5 * 60_000
    )
    return observations, {
        "hypothesis_id": "H-009",
        "analysis_unit": "breakout_event",
        "bar_period_minutes": 5,
        "covid_liquidity_excluded_from_primary": True,
        **metrics,
    }


def h010_analysis(ctx, params: dict) -> tuple[pl.DataFrame, dict]:
    """H-010: London liquidity-trough breakout-failure distribution."""
    _assert_exact_params(params, _H010_PARAMS)
    observations, metrics = _breakout_observations(
        ctx, params=params, timeframe_ms=15 * 60_000
    )
    return observations, {
        "hypothesis_id": "H-010",
        "analysis_unit": "breakout_event",
        "bar_period_minutes": 15,
        "covid_liquidity_excluded_from_primary": True,
        **metrics,
    }


def _h001_points(
    bars: pl.DataFrame, *, market_tz, clock, target_minutes: set[int]
) -> dict[tuple[str, int], tuple[int, int]]:
    """Return exact London wall-time close prices keyed by date and minute."""
    points: dict[tuple[str, int], tuple[int, int]] = {}
    for event_ts, close_mid2 in bars.select(
        "bar_close_ts_utc_ms", "close_mid2_ticks"
    ).iter_rows():
        local = utc_ms_to_dt(int(event_ts)).astimezone(market_tz)
        minute = local.hour * 60 + local.minute
        if (
            minute in target_minutes
            and local.date().weekday() < 5
            and clock.market_hours.is_open(int(event_ts) - 1)
        ):
            points[(local.date().isoformat(), minute)] = (
                int(event_ts),
                int(close_mid2),
            )
    return points


def _h001_observations(ctx, params: dict) -> tuple[pl.DataFrame, dict]:
    timeframe_ms = 15 * 60_000
    bars = _build_mid_bars(
        ctx, timeframe_ms=timeframe_ms, tick_size=params["tick_size"]
    )
    clock, market_tz = _market_timezone(ctx.symbol, params["market_tz"])
    offsets = (
        params["pressure_start_offset_minutes"],
        params["pressure_end_offset_minutes"],
        0,
        params["continuation_end_offset_minutes"],
    )
    target_minutes = {
        center["minute"] + offset
        for center in params["centers"]
        for offset in offsets
    }
    points = _h001_points(
        bars, market_tz=market_tz, clock=clock, target_minutes=target_minutes
    )
    electronic_start = date.fromisoformat(params["lbma_electronic_start"])

    records: list[dict[str, Any]] = []
    market_dates = sorted({key[0] for key in points})
    for market_date_text in market_dates:
        market_date = date.fromisoformat(market_date_text)
        segment = "electronic_auction" if market_date >= electronic_start else "old_fix"
        for center in params["centers"]:
            center_minute = center["minute"]
            required = [
                center_minute + params["pressure_start_offset_minutes"],
                center_minute + params["pressure_end_offset_minutes"],
                center_minute,
                center_minute + params["continuation_end_offset_minutes"],
            ]
            if any((market_date_text, minute) not in points for minute in required):
                continue
            pressure_start = points[(market_date_text, required[0])][1]
            pressure_end = points[(market_date_text, required[1])][1]
            center_price = points[(market_date_text, required[2])][1]
            continuation_end = points[(market_date_text, required[3])][1]
            pressure = pressure_end - pressure_start
            if pressure == 0:
                continue
            direction = 1 if pressure > 0 else -1
            records.append(
                {
                    "cohort": center["cohort"],
                    "value": (
                        (continuation_end - pressure_end) * direction / 2.0
                    ),
                    "event_ts_utc_ms": points[
                        (market_date_text, required[2])
                    ][0],
                    "market_date": market_date_text,
                    "window": center["name"],
                    "direction": direction,
                    "first_half_value": (
                        (center_price - pressure_end) * direction / 2.0
                    ),
                    "second_half_value": (
                        (continuation_end - center_price) * direction / 2.0
                    ),
                    "segment": segment,
                }
            )

    all_events = (
        pl.DataFrame(records, schema=_H001_SCHEMA)
        if records
        else _empty_frame(_H001_SCHEMA)
    )
    primary = all_events.filter(pl.col("segment") == "electronic_auction")
    metrics = {
        "forced_structure_break": {
            "break_date": params["lbma_electronic_start"],
            "old_fix": _cohort_only_summary(
                all_events.filter(pl.col("segment") == "old_fix")
            ),
            "electronic_auction": _cohort_only_summary(primary),
        },
        "treatment_half_window_decomposition": _h001_half_summary(all_events),
    }
    return primary, metrics


def _cohort_only_summary(frame: pl.DataFrame) -> dict:
    out = {}
    for cohort in ("treatment", "control"):
        values = frame.filter(pl.col("cohort") == cohort).get_column("value")
        out[cohort] = {
            "n": values.len(),
            "mean": float(values.mean()) if values.len() else None,
        }
    return out


def _h001_half_summary(frame: pl.DataFrame) -> dict:
    out = {}
    treatment = frame.filter(pl.col("cohort") == "treatment")
    for segment in ("old_fix", "electronic_auction"):
        subset = treatment.filter(pl.col("segment") == segment)
        out[segment] = {
            "n": subset.height,
            "first_half_mean": (
                float(subset.get_column("first_half_value").mean())
                if subset.height
                else None
            ),
            "second_half_mean": (
                float(subset.get_column("second_half_value").mean())
                if subset.height
                else None
            ),
        }
    return out


def h001_analysis(ctx, params: dict) -> tuple[pl.DataFrame, dict]:
    """H-001: PM-fix directional continuation with forced regime break."""
    _assert_exact_params(params, _H001_PARAMS)
    observations, metrics = _h001_observations(ctx, params)
    return observations, {
        "hypothesis_id": "H-001",
        "analysis_unit": "london_trading_day_window",
        "bar_period_minutes": 15,
        "primary_segment": "electronic_auction",
        **metrics,
    }


def frozen_screen_params(hypothesis_id: str) -> dict:
    """Expose immutable copies for source/config consistency checks."""
    mapping = {
        "H-009": _H009_PARAMS,
        "H-010": _H010_PARAMS,
        "H-001": _H001_PARAMS,
    }
    try:
        return deepcopy(mapping[hypothesis_id])
    except KeyError as exc:
        raise ValueError(f"unsupported S2 hypothesis: {hypothesis_id}") from exc
