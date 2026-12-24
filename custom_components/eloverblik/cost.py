"""Hourly cost statistic for the energy imported from Eloverblik.

Home Assistant only calculates costs from live state changes, so it can't do it
for energy that is imported afterwards. This multiplies each imported hour with
the price the recorder has stored for that hour.
"""
from datetime import datetime, timedelta, timezone
import logging

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import CONF_PRICE_ENTITY, DOMAIN

_LOGGER = logging.getLogger(__name__)

HOUR = 3600

# The cost of the last days is calculated again on each update, in case their
# energy has been revised.
RECALCULATE_DAYS = 8

# An hour without a stored price uses the last known price, if it isn't older
# than this. Otherwise the hour gets no cost.
MAX_PRICE_AGE = 6 * HOUR


def calculate_cost(energy: dict[int, float], prices: dict[int, float], total: float = 0) -> list[tuple[int, float]]:
    """Return (hour, cost sum) for each hour, continuing from total.

    energy holds the energy sums and prices the price per kWh, both by hour
    start timestamp. The first energy sum is only used as the starting point.
    Hours before the first known price are left out.
    """
    hours = sorted(energy)
    result = []
    price_hour = max((h for h in prices if hours and h <= hours[0]), default=None)

    for previous, hour in zip(hours, hours[1:]):
        if hour in prices:
            price_hour = hour
        if price_hour is None:
            continue
        if hour - price_hour <= MAX_PRICE_AGE:
            total += (energy[hour] - energy[previous]) * prices[price_hour]
        result.append((hour, total))

    return result


async def async_update_cost_statistic(
        hass: HomeAssistant,
        config: ConfigEntry,
        energy_statistic_id: str) -> None:
    """Add the cost of new hours, if the user has chosen a price sensor."""
    price_entity_id = config.options.get(CONF_PRICE_ENTITY)
    if not price_entity_id:
        return

    metering_point = config.data["metering_point"]
    recorder = get_instance(hass)
    # Wait until the energy that was just imported is stored. The recorder's
    # async_block_till_done doesn't wait for a task that is already running.
    stored_energy = hass.loop.create_future()
    recorder.queue_task(SynchronizeTask(stored_energy))
    await stored_energy

    cost_statistic_id = f"{DOMAIN}:{metering_point}_cost"
    last_cost = await recorder.async_add_executor_job(
        get_last_statistics, hass, 1, cost_statistic_id, True, {"sum"})

    start = datetime.fromtimestamp(0, timezone.utc)
    total = 0
    if last_cost.get(cost_statistic_id):
        start = (datetime.fromtimestamp(last_cost[cost_statistic_id][0]["start"], timezone.utc)
                 - timedelta(days=RECALCULATE_DAYS))
        stored = await _get_rows(hass, cost_statistic_id, start, {"sum"})
        # Continue from the first stored hour in the window
        start = datetime.fromtimestamp(stored[0]["start"], timezone.utc)
        total = stored[0]["sum"]

    energy = {
        round(row["start"]): row["sum"]
        for row in await _get_rows(hass, energy_statistic_id, start, {"sum"})
        if row.get("sum") is not None
    }
    # Price sensors with state class "total" have no mean, only a state
    prices = {
        round(row["start"]): row["mean"] if row.get("mean") is not None else row["state"]
        for row in await _get_rows(
            hass, price_entity_id, start - timedelta(seconds=MAX_PRICE_AGE), {"mean", "state"})
        if row.get("mean") is not None or row.get("state") is not None
    }
    if not prices:
        _LOGGER.warning(f"{price_entity_id} has no long-term statistics, so the energy cost can't be calculated")
        return

    statistics = [
        StatisticData(start=datetime.fromtimestamp(hour, timezone.utc), sum=cost)
        for hour, cost in calculate_cost(energy, prices, total)
    ]
    if not statistics:
        return

    async_add_external_statistics(
        hass,
        StatisticMetaData(
            name=f"Eloverblik Energy Cost {metering_point}",
            source=DOMAIN,
            statistic_id=cost_statistic_id,
            unit_of_measurement=hass.config.currency,
            unit_class=None,
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
        ),
        statistics)


async def _get_rows(hass: HomeAssistant, statistic_id: str, start: datetime, types: set[str]) -> list[dict]:
    """Return the stored hours of a statistic from start until now."""
    result = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, start, None, {statistic_id}, "hour", None, types)
    return result.get(statistic_id, [])
