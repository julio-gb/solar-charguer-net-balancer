"""Precio de la energía según día (laborable/festivo) y hora."""
from __future__ import annotations

from datetime import datetime

from .config import Config

# Festivos nacionales de fecha fija que la CNMC trata como P2 en la 2.0TD (Circular 3/2020).
NATIONAL_HOLIDAYS = frozenset({(1, 1), (1, 6), (5, 1), (8, 15), (10, 12), (11, 1), (12, 6), (12, 8), (12, 25)})


class Tariff:
    def __init__(self, config: Config):
        self._periods = config.tariff_periods
        self._holidays = config.holidays

    def is_workday(self, when: datetime, workday_override: bool | None = None) -> bool:
        """Laborable = lunes a viernes no festivo. Un sensor Workday de HA tiene prioridad."""
        if workday_override is not None:
            return workday_override
        return when.weekday() < 5 and when.date() not in self._holidays

    def price_at(self, when: datetime, workday_override: bool | None = None) -> float | None:
        kind = "laborable" if self.is_workday(when, workday_override) else "festivo"
        minute = when.hour * 60 + when.minute
        for period in self._periods:
            if period.days == kind and period.start_min <= minute < period.end_min:
                return period.price
        return None

    def power_period(self, when: datetime, workday_override: bool | None = None) -> str:
        """Periodo de potencia 2.0TD: P1 (punta) laborables de 8 a 24 h; P2 (valle) el resto.

        Para proteger el contador se elige el lado conservador: si las fuentes discrepan (festivo
        nacional fijo, lista de festivos, sensor Workday), gana P1, que tiene la potencia más baja.
        """
        if when.weekday() >= 5 or when.hour < 8:
            return "P2"
        if workday_override is True:
            return "P1"
        holiday = (when.month, when.day) in NATIONAL_HOLIDAYS or when.date() in self._holidays
        return "P2" if holiday else "P1"
