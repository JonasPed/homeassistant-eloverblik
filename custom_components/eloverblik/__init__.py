"""The Eloverblik integration."""
import asyncio
import logging
import sys
import json
from datetime import timedelta, datetime
import requests
import voluptuous as vol
from homeassistant.util import Throttle
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from pyeloverblik import eloverblik as pyeloverblik_module
from pyeloverblik.models import TimeSeries
from pyeloverblik.eloverblik import Eloverblik

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

CONFIG_SCHEMA = vol.Schema({DOMAIN: vol.Schema({})}, extra=vol.ALLOW_EXTRA)

PLATFORMS = ["sensor"]

MIN_TIME_BETWEEN_UPDATES = timedelta(minutes=60)
DEFAULT_HTTP_TIMEOUT = 30


def ensure_pyeloverblik_timeout(timeout: int = DEFAULT_HTTP_TIMEOUT) -> None:
    """Raise pyeloverblik's hardcoded 5s HTTP timeout to avoid ReadTimeoutError."""
    http_session = getattr(pyeloverblik_module, "http", None)
    if http_session is None or getattr(http_session, "_ha_timeout_patched", False):
        return

    original_request = http_session.request

    def _request_with_min_timeout(method, url, *args, **kwargs):
        current_timeout = kwargs.get("timeout")
        if current_timeout is None or (
            isinstance(current_timeout, (int, float)) and current_timeout < timeout
        ):
            kwargs["timeout"] = timeout
        return original_request(method, url, *args, **kwargs)

    http_session.request = _request_with_min_timeout
    http_session._ha_timeout_patched = True

# Eloverblik can return a day before all its hours are measured: the missing
# hours come with quality A02 ("not available") or A05 ("incomplete") and
# quantity 0, and pyeloverblik drops the quality. Used as they are, those zeros
# stay in the statistic for good, because the next fetch starts after the last
# imported hour. So only the days before the first incomplete day are used, and
# that day is fetched again on a later update. A day that is still incomplete
# after INCOMPLETE_GIVE_UP is used as it is, so a gap that is never filled
# can't stop the statistic.
#
# Days that are already in the statistic don't hold anything back: Eloverblik
# sometimes reports an already-delivered day as A02 again, and the statistic
# keeps its stored values for those hours (see EloverblikStatistic). The
# qualities are attached to each day as `qualities` for that purpose.
INCOMPLETE_QUALITIES = ("A02", "A05")
INCOMPLETE_GIVE_UP = timedelta(days=7)


def _drop_incomplete_days(parsed: dict, json_response, imported_until: datetime | None = None) -> dict:
    """Keep only the days before the first day that still misses hours.

    Days ending at or before imported_until are already in the statistic and
    are kept even when they are incomplete.
    """
    first_incomplete = None
    try:
        # pyeloverblik parses only the first time series, so check the same one
        time_series = json_response["result"][0]["MyEnergyData_MarketDocument"]["TimeSeries"][0]
        for period in time_series.get("Period") or []:
            points = period.get("Point") or []
            end = datetime.strptime(period["timeInterval"]["end"], "%Y-%m-%dT%H:%M:%S%z")
            if isinstance(parsed.get(end), TimeSeries):
                parsed[end].qualities = [p.get("out_Quantity.quality") for p in points]
            if not any(p.get("out_Quantity.quality") in INCOMPLETE_QUALITIES for p in points):
                continue
            if imported_until is not None and end <= imported_until:
                continue
            if datetime.now(end.tzinfo) - end > INCOMPLETE_GIVE_UP:
                _LOGGER.info(f"Eloverblik day ending {end} still misses hours after {INCOMPLETE_GIVE_UP.days} days, using it as it is")
                continue
            if first_incomplete is None or end < first_incomplete:
                first_incomplete = end
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        return parsed

    if first_incomplete is None:
        return parsed

    _LOGGER.debug(f"Eloverblik days from the one ending {first_incomplete} still miss hours, waiting for them")
    return {k: v for k, v in parsed.items() if isinstance(k, datetime) and k < first_incomplete}


async def async_setup(hass: HomeAssistant, config: dict):
    """Set up the Eloverblik component."""
    hass.data[DOMAIN] = {}
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up Eloverblik from a config entry."""
    refresh_token = entry.data['refresh_token']
    metering_point = entry.data['metering_point']
    
    hass.data[DOMAIN][entry.entry_id] = HassEloverblik(refresh_token, metering_point)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Unload a config entry."""
    unload_ok = all(
        await asyncio.gather(
            *[
                hass.config_entries.async_forward_entry_unload(entry, component)
                for component in PLATFORMS
            ]
        )
    )
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok

class HassEloverblik:
    def __init__(self, refresh_token, metering_point):
        ensure_pyeloverblik_timeout()
        self._client = Eloverblik(refresh_token)
        self._metering_point = metering_point

        self._day_data = None
        self._year_data = None
        self._tariff_data = None
        self._meter_reading_data = None

    def get_total_day(self):
        if self._day_data != None:
            return round(self._day_data.get_total_metering_data(), 3)
        else:
            return None
    
    def get_total_year(self):
        if self._year_data != None:
            return round(self._year_data.get_total_metering_data(), 3)
        else:
            return None

    def get_usage_hour(self, hour):
        if self._day_data != None:
            try:
                return round(self._day_data.get_metering_data(hour), 3)
            except IndexError:
                self._day_data.get_metering_data(23)
                _LOGGER.info(f"Unable to get data for hour {hour}. If siwtch to daylight saving day this is not an error.")
                return 0
        else:
            return None

    @Throttle(MIN_TIME_BETWEEN_UPDATES)
    def get_hourly_data(self, from_date: datetime, to_date: datetime, imported_until: datetime | None = None) -> dict[datetime, TimeSeries]:
        """Used to get hourly data for a meter between two dates."""

        try:
            raw_data = self._client.get_time_series(self._metering_point, from_date, to_date)
            if raw_data.status == 200:
                json_response = json.loads(raw_data.body)
                parsed = self._client._parse_result(json_response)
                return _drop_incomplete_days(parsed, json_response, imported_until)
            else:
                _LOGGER.warn(f"Error from eloverblik while getting historic data: {raw_data.status} - {raw_data.body}")
        except requests.exceptions.HTTPError as he:
            message = None
            if he.response.status_code == 401:
                message = f"Unauthorized error while accessing eloverblik.dk. Wrong or expired refresh token?"
            else:
                e = sys.exc_info()[1]
                message = f"Exception: {e}"

            _LOGGER.warn(message)
        except: 
            e = sys.exc_info()[1]
            _LOGGER.warn(f"Exception: {e}")

    def get_data_date(self):
        if self._day_data != None:
            return self._day_data.data_date.date().strftime('%Y-%m-%d')
        else:
            return None

    def get_metering_point(self):
        return self._metering_point

    def get_tariff_sum_hour(self, hour):
        if self._tariff_data != None:
            sum = 0.0
            for tariff in self._tariff_data.charges.values():
                if isinstance(tariff, list):
                    if len(tariff) == 24:
                        sum += tariff[hour - 1]
                    else:
                        _LOGGER.warning(f"Unexpected length of tariff array ({len(tariff)}), expected 24 entries.")
                else:
                    sum += float(tariff)

            return sum

        else:
            return None
        
    def meter_reading_date(self):
        if self._meter_reading_data != None:
            return self._meter_reading_data.reading_date
        else:
            return None
    
    def meter_reading(self):
        if self._meter_reading_data != None:
            return self._meter_reading_data.reading
        else:
            return None

    def _get_latest_complete_day(self) -> TimeSeries:
        """Like pyeloverblik's get_latest, but skips days that still miss hours."""
        raw_data = self._client.get_time_series(self._metering_point,
                                                from_date=datetime.now()-timedelta(days=8),
                                                to_date=datetime.now())
        if raw_data.status != 200:
            return TimeSeries(raw_data.status, None, None, raw_data.body)

        json_response = json.loads(raw_data.body)
        days = _drop_incomplete_days(self._client._parse_result(json_response), json_response)

        dates = [k for k in days if isinstance(k, datetime)]
        if dates:
            return days[max(dates)]
        if days:
            # pyeloverblik's own "no data yet" result
            return next(iter(days.values()))
        return TimeSeries(404, None, None, "No complete day in the last 8 days yet.")

    @Throttle(MIN_TIME_BETWEEN_UPDATES)
    def update_energy(self):
        _LOGGER.debug("Fetching energy data from Eloverblik")

        try: 
            day_data = self._get_latest_complete_day()
            if day_data.status == 200:
                self._day_data = day_data
            else:
                _LOGGER.warn(f"Error from eloverblik when getting day data: {day_data.status} - {day_data.detailed_status}")

            year_data = self._client.get_per_month(self._metering_point)
            if year_data.status == 200:
                self._year_data = year_data
            else:
                _LOGGER.warn(f"Error from eloverblik when getting year data: {year_data.status} - {year_data.detailed_status}")
        except requests.exceptions.HTTPError as he:
            message = None
            if he.response.status_code == 401:
                message = f"Unauthorized error while accessing eloverblik.dk. Wrong or expired refresh token?"
            else:
                e = sys.exc_info()[1]
                message = f"Exception: {e}"

            _LOGGER.warn(message)
        except: 
            e = sys.exc_info()[1]
            _LOGGER.warn(f"Exception: {e}")

        _LOGGER.debug("Done fetching energy data from Eloverblik")

    @Throttle(MIN_TIME_BETWEEN_UPDATES)
    def update_tariffs(self):
        _LOGGER.debug("Fetching tariff data from Eloverblik")

        try: 
            tariff_data = self._client.get_tariffs(self._metering_point)
            if tariff_data.status == 200:
                self._tariff_data = tariff_data
            else:
                _LOGGER.warn(f"Error from eloverblik when getting tariff data: {tariff_data.status} - {tariff_data.detailed_status}")
        except requests.exceptions.HTTPError as he:
            message = None
            if he.response.status_code == 401:
                message = f"Unauthorized error while accessing eloverblik.dk. Wrong or expired refresh token?"
            else:
                e = sys.exc_info()[1]
                message = f"Exception: {e}"

            _LOGGER.warn(message)
        except: 
            e = sys.exc_info()[1]
            _LOGGER.warn(f"Exception: {e}")

        _LOGGER.debug("Done fetching tariff data from Eloverblik")

    @Throttle(MIN_TIME_BETWEEN_UPDATES)
    def update_meter_reading(self):
        _LOGGER.debug("Fetching meter reading data from Eloverblik")

        try: 
            meter_reading_data = self._client.get_meter_reading_latest(self._metering_point)
            if meter_reading_data.status == 200:
                self._meter_reading_data = meter_reading_data
            else:
                _LOGGER.info(f"Error from eloverblik when getting meter reading data: {meter_reading_data.status} - {meter_reading_data.detailed_status}. This is not a bug. Just an indication that data is not available in Eloverblik.dk.")
        except requests.exceptions.HTTPError as he:
            message = None
            if he.response.status_code == 401:
                message = f"Unauthorized error while accessing eloverblik.dk. Wrong or expired refresh token?"
            else:
                e = sys.exc_info()[1]
                message = f"Exception: {e}"

            _LOGGER.warn(message)
        except: 
            e = sys.exc_info()[1]
            _LOGGER.warn(f"Exception: {e}")

        _LOGGER.debug("Done fetching meter reading data from Eloverblik")
