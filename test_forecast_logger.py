#!/usr/bin/env python3
"""Tests for forecast_logger's BOM daily forecast parsing."""

import unittest
from datetime import date, datetime, timedelta, timezone
from unittest import mock

import forecast_logger as fl


def bom_xml(issue_local, first_start_hour, days=7, missing_max=(), drop=()):
    """IDN10035-shaped XML: a text area and a precis area with one period per
    day from issue_local's date. Period 0 of the precis area starts at
    first_start_hour; days in missing_max have no max, periods in drop are
    left out of both areas."""
    tz = fl.CANBERRA_TZ
    issued = issue_local.replace(tzinfo=tz)
    day0 = issue_local.date()
    text, precis = [], []
    for i in range(days):
        if i in drop:
            continue
        d = day0 + timedelta(days=i)
        start = datetime(d.year, d.month, d.day, tzinfo=tz)
        text.append('<forecast-period index="%d" start-time-local="%s">'
                    '<text type="forecast">Sunny day %d.</text></forecast-period>'
                    % (i, start.isoformat(), i))
        if i == 0:
            start = start.replace(hour=first_start_hour)
        temps = ('' if i == 0 else '<element type="air_temperature_minimum">10</element>')
        if i not in missing_max:
            temps += '<element type="air_temperature_maximum">%d</element>' % (25 + i)
        precis.append('<forecast-period index="%d" start-time-local="%s">'
                      '<element type="forecast_icon_code">1</element>%s'
                      '<text type="precis">Sunny.</text>'
                      '<text type="probability_of_precipitation">5%%</text></forecast-period>'
                      % (i, start.isoformat(), temps))
    return ('<product><amoc><issue-time-utc>%s</issue-time-utc></amoc><forecast>'
            '<area aac="%s">%s</area><area aac="%s">%s</area></forecast></product>'
            % (issued.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
               fl.BOM_TEXT_AAC, ''.join(text), fl.BOM_PRECIS_AAC, ''.join(precis)))


def parse(xml, issue_local):
    """parse_bom_daily as if run an hour after the issue."""
    now = issue_local.replace(tzinfo=fl.CANBERRA_TZ) + timedelta(hours=1)
    real = datetime

    class FakeDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz) if tz else now.replace(tzinfo=None)
    with mock.patch.object(fl, 'datetime', FakeDatetime):
        assert fl.datetime is not real
        return fl.parse_bom_daily(xml)


MORNING = datetime(2026, 12, 13, 6, 23)
EVENING = datetime(2026, 12, 13, 16, 20)


class BomDaily(unittest.TestCase):
    def test_morning_issue(self):
        r = parse(bom_xml(MORNING, 4), MORNING)
        self.assertEqual(len(r['data']), 7)
        self.assertEqual(r['data'][0]['temp_max'], 25)
        self.assertEqual(r['data'][0]['date'], '2026-12-12T13:00:00Z')

    def test_evening_issue_today_without_max(self):
        r = parse(bom_xml(EVENING, 16, missing_max=(0,)), EVENING)
        self.assertIsNone(r['data'][0]['temp_max'])
        self.assertEqual(r['data'][1]['temp_max'], 26)

    def test_afternoon_issue_period_starting_at_midnight(self):
        # judged by the issue time when the period start doesn't say
        parse(bom_xml(EVENING, 0, missing_max=(0,)), EVENING)

    def test_morning_issue_without_todays_max(self):
        with self.assertRaisesRegex(ValueError, 'no max for today'):
            parse(bom_xml(MORNING, 4, missing_max=(0,)), MORNING)

    def test_missing_period_0(self):
        # tomorrow must not inherit period 0's allowance for a missing max
        xml = bom_xml(EVENING, 16, missing_max=(1,), drop=(0,))
        with self.assertRaisesRegex(ValueError, 'no period 0'):
            parse(xml, EVENING)

    def test_too_few_complete_days(self):
        with self.assertRaisesRegex(ValueError, 'only 4 days'):
            parse(bom_xml(MORNING, 4, missing_max=(2, 3, 5)), MORNING)

    def test_stale_and_future_issue(self):
        xml = bom_xml(MORNING, 4)
        with self.assertRaisesRegex(ValueError, 'days ago'):
            parse(xml, MORNING + timedelta(days=3))
        with self.assertRaisesRegex(ValueError, 'days ago'):
            parse(xml, MORNING - timedelta(hours=2))

    def test_rest_of_today(self):
        issued = EVENING.replace(tzinfo=fl.CANBERRA_TZ).astimezone(timezone.utc)
        start = EVENING.replace(tzinfo=fl.CANBERRA_TZ)
        self.assertTrue(fl.rest_of_today({'period': '0', 'start': start}, issued))
        self.assertFalse(fl.rest_of_today({'period': '1', 'start': start}, issued))
        # period 0 of a different day than the issue
        self.assertFalse(fl.rest_of_today(
            {'period': '0', 'start': start + timedelta(days=1)}, issued))
        self.assertEqual(date(2026, 12, 13), start.date())


if __name__ == '__main__':
    unittest.main()
