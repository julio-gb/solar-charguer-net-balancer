"""Carga y validación de la configuración del addon (/data/options.json)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

OPTIONS_PATH = Path("/data/options.json")


@dataclass(frozen=True)
class TariffPeriod:
    days: str  # "laborable" | "festivo"
    start_min: int  # minutos desde 00:00
    end_min: int  # minutos desde 00:00 (1440 = 24:00)
    price: float  # €/kWh


@dataclass(frozen=True)
class PowerChange:
    since: date  # primer día (incluido) en que rige esta potencia
    p1_kw: float
    p2_kw: float


@dataclass(frozen=True)
class Config:
    generation_power_entity: str
    home_power_entity: str
    charger_power_entity: str
    generation_energy_entity: str
    home_energy_entity: str
    charger_energy_entity: str
    charger_start_entity: str
    charger_current_entity: str
    charger_stop_entity: str = ""
    charger_current_apply_entity: str = ""
    charger_current_readback_entity: str = ""
    charger_state_entity: str = ""
    charger_charging_states: tuple[str, ...] = ("charging",)
    charger_unplugged_states: tuple[str, ...] = ("unplugged",)
    car_soc_entity: str = ""
    workday_entity: str = ""
    voltage: int = 230
    min_current: int = 6
    max_current: int = 21
    # OBSOLETOS desde la 0.10: los límites por periodo se derivan de la potencia contratada de la
    # tarifa (un solo dato). Se aceptan para no invalidar opciones antiguas, pero se ignoran.
    max_current_p1: int = 0
    max_current_p2: int = 0
    # DLB virtual: techo dinámico de intensidad para que casa + coche no superen la potencia contratada.
    voltage_entity: str = ""  # tensión real de la red (V); si falta se usa `voltage`
    # Potencia de la casa para el DLB. Mejor la lectura directa del medidor (Shelly): los sensores derivados
    # (min_max, template) solo se refrescan al cambiar y parecerían caducados. Si falta, home_power_entity.
    dlb_home_entity: str = ""
    dlb_margin_w: int = 60  # margen bajo la potencia contratada
    dlb_interval_seconds: int = 5
    dlb_pause_delay_seconds: int = 10  # tiempo por debajo del mínimo antes de pausar la carga
    dlb_up_hold_seconds: int = 60  # margen sostenido antes de subir la intensidad
    dlb_resume_hold_seconds: int = 180  # margen sostenido antes de reanudar tras una pausa
    dlb_data_max_age_seconds: int = 90  # antigüedad máxima de la potencia del hogar
    poll_interval_seconds: int = 30
    decision_interval_minutes: int = 5
    end_of_hour_window_minutes: int = 10
    hour_close_delay_minutes: int = 10
    safety_margin_wh: int = 50
    strategy: str = "acumulado"
    surplus_factor: float = 0.5
    home_includes_charger: bool = False
    charger_energy_source: str = "potencia"
    min_on_minutes: int = 5
    min_off_minutes: int = 5
    disconnect_tolerance_seconds: int = 120
    disconnect_notify_minutes: int = 15
    coverage_target_percent: int = 50
    compensation_price: float = 0.02
    contracted_power_p1_kw: float = 4.9
    contracted_power_p2_kw: float = 4.9
    power_price_p1: float = 0.097075
    power_price_p2: float = 0.027075
    social_bonus_per_day: float = 0.02466
    meter_rental_per_day: float = 0.02663
    electricity_tax_percent: float = 5.11269632
    vat_percent: float = 21.0
    car_battery_kwh: float = 46.0
    charging_efficiency: float = 0.9
    holidays: frozenset[date] = field(default_factory=frozenset)
    tariff_periods: tuple[TariffPeriod, ...] = ()
    # Cambios de potencia contratada con fecha: los días anteriores al primero usan contracted_power_*.
    power_changes: tuple[PowerChange, ...] = ()
    log_level: str = "info"


def power_on(cfg: Config, day: date) -> tuple[float, float]:
    """Potencia contratada (P1, P2) que regía el día `day`."""
    p1, p2 = cfg.contracted_power_p1_kw, cfg.contracted_power_p2_kw
    for change in cfg.power_changes:
        if change.since <= day:
            p1, p2 = change.p1_kw, change.p2_kw
    return p1, p2


def contracted_kw(cfg: Config, period: str, day: date) -> float:
    """Potencia contratada (kW) del periodo 'P1' o 'P2' el día `day`: la misma de la tarifa."""
    p1, p2 = power_on(cfg, day)
    return p1 if period == "P1" else p2


def static_limit(cfg: Config, period: str, day: date) -> int:
    """Intensidad máxima (A) que cabe en el periodo con la casa en reposo: se deriva de la
    potencia contratada menos el margen del DLB, a la tensión alta de referencia (sin pasarse)."""
    kw = contracted_kw(cfg, period, day) - cfg.dlb_margin_w / 1000.0
    amps = int(max(0, round(kw * 1000)) // cfg.voltage)
    return max(0, min(cfg.max_current, amps))


class ConfigError(ValueError):
    pass


def _hhmm_to_min(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def parse_config(raw: dict) -> Config:
    required = [
        "generation_power_entity",
        "home_power_entity",
        "charger_power_entity",
        "generation_energy_entity",
        "home_energy_entity",
        "charger_energy_entity",
        "charger_start_entity",
        "charger_current_entity",
    ]
    raw = dict(raw)
    # Compatibilidad con la v0.1/0.2 (un único interruptor).
    if not str(raw.get("charger_start_entity") or "").strip() and raw.get("charger_switch_entity"):
        raw["charger_start_entity"] = raw["charger_switch_entity"]
    missing = [key for key in required if not str(raw.get(key) or "").strip()]
    if missing:
        raise ConfigError(f"Faltan entidades obligatorias: {', '.join(missing)}")

    periods = []
    for item in raw.get("tariff_periods") or []:
        start, end = _hhmm_to_min(item["start"]), _hhmm_to_min(item["end"])
        if end <= start:
            raise ConfigError(f"Tramo de tarifa inválido {item['start']}-{item['end']}")
        periods.append(TariffPeriod(item["days"], start, end, float(item["price"])))
    if not periods:
        raise ConfigError("Debe definirse al menos un tramo de tarifa")

    min_current = int(raw.get("min_current", 6))
    max_current = int(raw.get("max_current", 21))
    if max_current < min_current:
        raise ConfigError("max_current debe ser mayor o igual que min_current")
    if not 0 <= int(raw.get("dlb_margin_w", 60)) <= 1000:
        raise ConfigError("dlb_margin_w debe estar entre 0 y 1000")

    known = {f for f in Config.__dataclass_fields__}
    values = {k: v for k, v in raw.items() if k in known}
    optional = ("car_soc_entity", "workday_entity", "charger_stop_entity", "charger_current_apply_entity",
                "charger_current_readback_entity", "charger_state_entity", "voltage_entity", "dlb_home_entity")
    for key in optional:
        values[key] = str(values.get(key) or "").strip()
    start_domain = values["charger_start_entity"].split(".", 1)[0]
    if start_domain == "button" and not values["charger_stop_entity"]:
        raise ConfigError("Con un botón de iniciar carga hace falta también el botón de parar carga")
    for key, default in (("charger_charging_states", ("charging",)), ("charger_unplugged_states", ("unplugged",))):
        items = values.get(key, default)
        if isinstance(items, str):
            items = items.split(",")
        values[key] = tuple(str(i).strip().lower() for i in items if str(i).strip())
    if values.get("charger_energy_source", "potencia") not in ("potencia", "contador"):
        raise ConfigError("Fuente de energía del cargador no válida")
    if values.get("strategy", "acumulado") not in ("acumulado", "prevision"):
        raise ConfigError("Estrategia no válida")
    values["home_includes_charger"] = str(values.get("home_includes_charger", False)).lower() in ("true", "1", "si", "sí", "on")
    values["holidays"] = frozenset(date.fromisoformat(d) for d in raw.get("holidays") or [])
    values["tariff_periods"] = tuple(periods)
    values["power_changes"] = tuple(sorted(
        (PowerChange(date.fromisoformat(str(c["since"])), float(c["p1"]), float(c["p2"]))
         for c in raw.get("power_changes") or []), key=lambda c: c.since))
    return Config(**values)


def load_config(path: Path = OPTIONS_PATH) -> Config:
    return parse_config(json.loads(path.read_text(encoding="utf-8")))
