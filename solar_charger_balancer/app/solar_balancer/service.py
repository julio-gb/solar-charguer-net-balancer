"""Orquestación: lectura de HA, balance horario, decisiones, cargador y publicación MQTT."""
from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from dataclasses import replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .billing import compensation_effect, compute_bill, month_forecast, solar_value
from .charger import Charger, ChargerEntities, ChargerReadings
from .config import Config, contracted_kw, power_on, static_limit
from . import datadis
from .controller import ControlInputs, ControlParams, decide, minutes_left_in_hour
from .dlb import Dlb, DlbInputs, DlbOutput, DlbParams
from .energy import CounterTracker, HourRecord, compute_stats, coverage, daily_history, month_split
from .forced import ForcedCharge, ScheduleError, parse_start
from .ha_client import HAClient, HAError, is_available, to_float
from .soc import SocEstimator
from .storage import save_state
from .tariff import Tariff

_LOGGER = logging.getLogger(__name__)
VERSION = "0.10.3"
KEEP_DAYS = 400
TRACE_LEN = 2500
# Una potencia doméstica mayor que esto es una lectura errónea del sensor (p. ej. el Beny
# a veces reporta 409,6 kW durante unos segundos) y se descarta.
MAX_PLAUSIBLE_KW = 30.0
EV_SPIKE_HOLD_MINUTES = 3
NOTIFICATION_ID = "solar_charger_balancer_offline"
DLB_NOTIFICATION_ID = "solar_charger_balancer_dlb"
HOLD_MAX_MINUTES = 20  # parada por reinicio: caduca sola aunque nadie la libere
HOLD_RELEASE_AFTER_S = 90  # Home Assistant de nuevo operativo durante este tiempo -> se reanuda
SHUTDOWN_STOP_TIMEOUT_S = 6


def _stamp(state: dict | None) -> datetime | None:
    """Momento en que el sensor reportó por última vez."""
    if not state:
        return None
    raw = state.get("last_reported") or state.get("last_updated")
    try:
        return datetime.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def _raw_stamp(state: dict | None) -> str | None:
    if not state:
        return None
    return f"{state.get('state')}@{state.get('last_updated', '')[11:19]}"


def hour_start(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


class Balancer:
    def __init__(self, config: Config, ha: HAClient, tz: ZoneInfo, publisher=None):
        self.cfg = config
        self.ha = ha
        self.tz = tz
        self.pub = publisher  # MqttBridge o None (tests)
        self.tariff = Tariff(config)
        self.params = ControlParams(
            voltage=config.voltage, min_current=config.min_current, max_current=config.max_current,
            decision_interval_min=config.decision_interval_minutes, end_window_min=config.end_of_hour_window_minutes,
            margin_wh=config.safety_margin_wh, min_on_min=config.min_on_minutes, min_off_min=config.min_off_minutes,
            strategy=config.strategy, surplus_factor=config.surplus_factor,
        )
        self.charger = Charger(ha, ChargerEntities(
            start=config.charger_start_entity, current=config.charger_current_entity,
            stop=config.charger_stop_entity, current_apply=config.charger_current_apply_entity,
            current_readback=config.charger_current_readback_entity, state=config.charger_state_entity,
            charging_states=config.charger_charging_states, unplugged_states=config.charger_unplugged_states))
        self.counters = {k: CounterTracker() for k in ("gen", "home", "ev")}
        self.records: list[HourRecord] = []
        self.hour: datetime | None = None
        self.acc = {"gen": 0.0, "home": 0.0, "ev": 0.0}
        # Hora anterior aún abierta durante unos minutos para recibir la energía que los
        # sensores (FusionSolar, cada ~5 min) reportan con retraso.
        self.prev: dict | None = None
        self.stamps: dict[str, datetime | None] = {"gen": None, "home": None, "ev": None}
        self.ev_total = 0.0
        self.powers: dict[str, float | None] = {"gen": None, "home": None, "ev": None}
        self.workday_override: bool | None = None
        self.enabled = True
        self.forced: ForcedCharge | None = None
        self.forced_inputs = {"start": "00:00", "hours": 4.0, "current": config.max_current}
        self.forced_message = "Sin carga programada"
        self.stats_view = "General"
        self.datadis = datadis.Reconciliation()
        self.datadis_due: datetime | None = None
        self.soc = SocEstimator(config.car_battery_kwh, config.charging_efficiency)
        self.last_switch: datetime | None = None
        self.last_decision_at: datetime | None = None
        self.decision = None
        self.mode = "Iniciando"
        self.events: deque[dict] = deque(maxlen=30)
        # Traza de diagnóstico: una entrada por decisión u orden enviada (≈ 7 días).
        self.trace: deque[dict] = deque(maxlen=TRACE_LEN)
        self._stamps_raw: dict[str, str | None] = {}
        self.notified_offline = False
        self.offline_logged = False
        self._decided = False
        self._ev_power_prev: tuple[datetime, float] | None = None  # (momento, kW) de la lectura anterior
        # Tras descartar una potencia imposible del cargador, su contador de energía (que suele
        # integrar esa potencia) también se ignora un rato para que el pico no entre por ahí.
        self._ev_spike_until: datetime | None = None
        self.wake = asyncio.Event()
        # Petición de la carga solar o forzada (encender, amperios) antes de aplicar el DLB. El cargador
        # recibe el resultado de combinarla con el techo del DLB (_apply).
        self.request: tuple[bool, int] | None = None
        self.dlb = Dlb(DlbParams(
            min_current=config.min_current, max_current=config.max_current, margin_kw=config.dlb_margin_w / 1000.0,
            voltage_high=float(config.voltage), voltage_low=round(config.voltage * 0.96),
            pause_delay_s=config.dlb_pause_delay_seconds, up_hold_s=config.dlb_up_hold_seconds,
            resume_hold_s=config.dlb_resume_hold_seconds, data_max_age_s=config.dlb_data_max_age_seconds))
        self.dlb_active = True  # False = solo registra lo que haría, sin limitar la carga
        self.dlb_out: DlbOutput | None = None
        self.hold_until: datetime | None = None  # parada temporal por reinicio de HA o del addon
        self._hold_ok_since: datetime | None = None
        self.restart_stop = False
        self._last_final: tuple[bool, int] | None = None
        self._was_limited = False
        self._io = asyncio.Lock()
        self._dlb_running = False  # el ciclo rápido está en marcha: hasta su primer resultado no se arranca nada

    # ------------------------------------------------------------------ estado
    def restore(self, data: dict, now: datetime) -> None:
        self.records = [HourRecord.from_dict(r) for r in data.get("records", [])]
        self.enabled = data.get("enabled", True)
        self.dlb_active = data.get("dlb_active", True)
        if data.get("hold_until"):
            until = datetime.fromisoformat(data["hold_until"])
            self.hold_until = until if until > now else None
        if data.get("restart_stop"):
            self.event("Arranque tras una parada por reinicio: la carga se reanuda cuando el DLB lo permita")
        self.stats_view = data.get("stats_view", "General")
        self.forced_inputs.update(data.get("forced_inputs", {}))
        if data.get("forced"):
            self.forced = ForcedCharge.from_dict(data["forced"])
            self.forced_message = f"Programada: {self.forced.describe()}"
        self.soc.load(data.get("soc", {}))
        self.ev_total = data.get("ev_total", 0.0)
        for item in data.get("trace", []):
            self.trace.append(item)
        for event in data.get("events", []):
            self.events.append(event)
        if data.get("prev"):
            self._close_hour(datetime.fromisoformat(data["prev"]["hour"]), data["prev"]["acc"])
        saved_hour = data.get("hour")
        if saved_hour and datetime.fromisoformat(saved_hour) == hour_start(now):
            self.hour = datetime.fromisoformat(saved_hour)
            self.acc.update(data.get("acc", {}))
            for key, last in data.get("counters", {}).items():
                self.counters[key].last = last
        elif saved_hour:
            # La hora guardada ya terminó: se cierra tal cual y se toman referencias nuevas
            # para no atribuir a la hora actual la energía del tiempo sin servicio.
            self._close_hour(datetime.fromisoformat(saved_hour), {**self.acc, **data.get("acc", {})})
            self.hour = hour_start(now)

    def snapshot(self) -> dict:
        return {
            "records": [r.to_dict() for r in self.records],
            "hour": self.hour.isoformat() if self.hour else None,
            "acc": self.acc,
            "prev": {"hour": self.prev["hour"].isoformat(), "acc": self.prev["acc"]} if self.prev else None,
            "counters": {k: c.last for k, c in self.counters.items()},
            "ev_total": self.ev_total,
            "enabled": self.enabled,
            "dlb_active": self.dlb_active,
            "hold_until": self.hold_until.isoformat() if self.hold_until else None,
            "restart_stop": self.restart_stop,
            "stats_view": self.stats_view,
            "forced": self.forced.to_dict() if self.forced else None,
            "forced_inputs": self.forced_inputs,
            "soc": self.soc.to_dict(),
            "events": list(self.events),
            "trace": list(self.trace),
        }

    # ------------------------------------------------------------------ utilidades
    def now(self) -> datetime:
        return datetime.now(self.tz)

    def event(self, text: str, level: str = "info") -> None:
        stamp = self.now()
        self.events.appendleft({"time": stamp.strftime("%d/%m %H:%M"), "level": level, "text": text})
        _LOGGER.log(logging.getLevelName(level.upper()), text)

    def power_period_at(self, when: datetime) -> str:
        return self.tariff.power_period(when, self.workday_override)

    def max_current_at(self, when: datetime) -> int:
        """Intensidad máxima con la casa en reposo a esa hora: se deriva de la potencia contratada de la tarifa."""
        return static_limit(self.cfg, self.power_period_at(when), when.date())

    def _price(self, when: datetime) -> float:
        price = self.tariff.price_at(when, self.workday_override)
        return price if price is not None else 0.0

    def _record(self, hour: datetime, acc: dict) -> HourRecord:
        return HourRecord(hour.isoformat(), acc["gen"], acc["home"], acc["ev"],
                          self._price(hour), self.cfg.compensation_price)

    def current_record(self) -> HourRecord:
        return self._record(self.hour or hour_start(self.now()), self.acc)

    def _close_hour(self, hour: datetime, acc: dict) -> None:
        record = self._record(hour, acc)
        self.records.append(record)
        limit = self.now() - timedelta(days=KEEP_DAYS)
        self.records = [r for r in self.records if r.start >= limit]
        if self.pub:
            self.pub.publish_state("hour_balance_closed", round(record.balance * 1000), {
                "hora": record.start.strftime("%d/%m %H:00"), "generacion_kwh": round(record.gen, 3),
                "hogar_kwh": round(record.home, 3), "cargador_kwh": round(record.ev, 3),
                "importado_kwh": round(record.grid_import, 3), "coche_solar_kwh": round(record.ev_solar, 3),
            })

    # ------------------------------------------------------------------ comandos MQTT
    def handle_command(self, key: str, payload: str) -> None:
        now = self.now()
        if key == "enabled":
            self.enabled = payload.upper() == "ON"
            if not self.enabled:
                self.request = None
                self._last_final, self._was_limited = None, False
                self.charger.release()
            self.event("Control automático " + ("activado" if self.enabled else "desactivado"))
            self.last_decision_at = None
        elif key == "dlb_enabled":
            self.dlb_active = payload.upper() == "ON"
            self.event("DLB " + ("activo: limita la carga" if self.dlb_active else "en modo solo registro"))
            self._apply(now)
        elif key == "hold_restart":
            self.hold_until = now + timedelta(minutes=HOLD_MAX_MINUTES)
            self._hold_ok_since = None
            self.event("Carga parada temporalmente por un reinicio de Home Assistant")
            self.last_decision_at = None
            self._apply(now)
        elif key == "release_hold":
            self._release_hold("manual")
        elif key == "maintenance":
            self._maintenance(payload)
        elif key == "stats_view":
            if payload in ("General", "Coche", "Hogar"):
                self.stats_view = payload
        elif key == "forced_start":
            self.forced_inputs["start"] = payload.strip()
        elif key in ("forced_hours", "forced_current"):
            try:
                value = float(payload)
            except ValueError:
                _LOGGER.warning("Valor no válido para %s: %r", key, payload)
                return
            if key == "forced_hours":
                self.forced_inputs["hours"] = value
            else:
                top = max(static_limit(self.cfg, "P1", now.date()), static_limit(self.cfg, "P2", now.date()))
                self.forced_inputs["current"] = max(self.cfg.min_current, min(top, int(value)))
        elif key == "forced_schedule":
            try:
                start = parse_start(self.forced_inputs["start"], now)
                self.forced = ForcedCharge.create(start, float(self.forced_inputs["hours"]),
                                                  int(self.forced_inputs["current"]), now)
                self.forced_message = f"Programada: {self.forced.describe()}"
                self.event(f"Carga forzada programada {self.forced.describe()}")
            except (ScheduleError, ValueError) as err:
                self.forced_message = f"Error: {err}"
                self.event(f"No se pudo programar la carga forzada: {err}", "warning")
        elif key == "forced_cancel":
            if self.forced:
                self.event("Carga forzada cancelada")
            self.forced = None
            self.forced_message = "Sin carga programada"
            self.last_decision_at = None
        self.wake.set()

    def _maintenance(self, payload: str) -> None:
        """Corrección manual de una hora ya registrada o en curso, tras una lectura errónea:

        {"accion": "ajustar", "campo": "gen" | "home" | "ev", "hora": "<ISO>", "kwh": -1.2}
        («ajustar_coche» equivale a campo «ev»). Las correcciones del coche también ajustan el
        total usado para estimar la batería.
        """
        names = {"gen": "generación", "home": "hogar", "ev": "coche"}
        try:
            data = json.loads(payload)
            action = data.get("accion")
            if action == "ajustar_coche":
                field = "ev"
            elif action == "ajustar" and data.get("campo") in names:
                field = data["campo"]
            else:
                raise ValueError("acción o campo desconocido")
            hour, kwh = hour_start(datetime.fromisoformat(data["hora"])), float(data["kwh"])
        except (ValueError, KeyError, TypeError) as err:
            self.event(f"Mantenimiento: orden no válida ({err})", "warning")
            return
        targets = [r for r in self.records if r.start == hour]
        if targets:
            setattr(targets[0], field, max(0.0, getattr(targets[0], field) + kwh))
        elif self.hour == hour:
            self.acc[field] = max(0.0, self.acc[field] + kwh)
        elif self.prev and self.prev["hour"] == hour:
            self.prev["acc"][field] = max(0.0, self.prev["acc"][field] + kwh)
        else:
            self.event(f"Mantenimiento: no hay datos de la hora {hour:%d/%m %H:00}", "warning")
            return
        if field == "ev":
            self.ev_total = max(0.0, self.ev_total + kwh)
        self.event(f"Corrección manual: {names[field]} {kwh:+.3f} kWh en la hora {hour:%d/%m %H:00}", "warning")

    # ------------------------------------------------------------------ ciclo
    async def _read(self, entity_id: str) -> dict | None:
        if not entity_id:
            return None
        try:
            return await self.ha.get_state(entity_id)
        except HAError as err:
            _LOGGER.debug("Lectura fallida %s: %s", entity_id, err)
            return None

    async def poll(self) -> None:
        now = self.now()
        if self.hour is None:
            self.hour = hour_start(now)
        if hour_start(now) != self.hour:
            if self.prev:
                self._close_hour(self.prev["hour"], self.prev["acc"])
            self.prev = {"hour": self.hour, "acc": self.acc}
            self.hour = hour_start(now)
            self.acc = {"gen": 0.0, "home": 0.0, "ev": 0.0}
            self.last_decision_at = None

        c = self.cfg
        ids = [c.generation_power_entity, c.home_power_entity, c.charger_power_entity,
               c.generation_energy_entity, c.home_energy_entity, c.charger_energy_entity,
               c.charger_start_entity, c.charger_current_entity, c.charger_current_readback_entity,
               c.charger_state_entity, c.car_soc_entity, c.workday_entity]
        (p_gen, p_home, p_ev, e_gen, e_home, e_ev, ch_start, ch_cur, ch_readback, ch_state, soc,
         workday) = await asyncio.gather(*(self._read(i) for i in ids))

        self.powers = {"gen": to_float(p_gen), "home": to_float(p_home), "ev": to_float(p_ev)}
        for key, kw in self.powers.items():
            if kw is not None and abs(kw) > MAX_PLAUSIBLE_KW:
                self.powers[key] = None
                self.event(f"Lectura de potencia descartada por imposible ({key}: {kw:g} kW)", "warning")
                if key == "ev":
                    self._ev_spike_until = now + timedelta(minutes=EV_SPIKE_HOLD_MINUTES)
        if c.home_includes_charger and self.powers["home"] is not None:
            self.powers["home"] = max(0.0, self.powers["home"] - (self.powers["ev"] or 0.0))
        self.workday_override = (workday["state"] == "on") if is_available(workday) else None
        deltas = {k: self.counters[k].update(to_float(st)) for k, st in (("gen", e_gen), ("home", e_home), ("ev", e_ev))}
        ev_window = None
        if c.charger_energy_source == "potencia":
            integrated, ev_window = self._integrate_ev_power(now)
            if ev_window is not None:
                deltas["ev"] = integrated
            # Si falta la potencia (corte o reinicio), ese tramo se cubre con el contador de energía.
        if ev_window is None and self._ev_spike_until and now <= self._ev_spike_until and deltas["ev"] > 0:
            self.event(f"Energía del cargador descartada tras un pico de potencia ({deltas['ev']:.3f} kWh)", "warning")
            deltas["ev"] = 0.0
        if c.home_includes_charger:
            deltas["home"] = max(0.0, deltas["home"] - deltas["ev"])
        for key, state in (("gen", e_gen), ("home", e_home), ("ev", e_ev)):
            if key == "ev" and ev_window:
                self._allocate(key, deltas[key], *ev_window)
                continue
            stamp = _stamp(state) or now
            self._allocate(key, deltas[key], self.stamps[key], stamp)
            if is_available(state):
                self.stamps[key] = stamp
        self.ev_total += deltas["ev"]
        self._stamps_raw = {"gen_kw": _raw_stamp(p_gen), "home_kw": _raw_stamp(p_home),
                            "gen_kwh": _raw_stamp(e_gen), "home_kwh": _raw_stamp(e_home), "ev_kwh": _raw_stamp(e_ev)}
        if self.prev and now >= self.hour + timedelta(minutes=self.cfg.hour_close_delay_minutes):
            self._close_hour(self.prev["hour"], self.prev["acc"])
            self.prev = None
            self._publish_datadis(now)

        if is_available(soc):
            stamp = soc.get("last_updated") or soc.get("last_changed")
            if self.soc.update_real(to_float(soc, unit_aware=False), stamp, self.ev_total):
                self.event(f"Batería del coche (dato real): {to_float(soc, unit_aware=False):.0f} %")

        await self._ingest_charger(ChargerReadings(ch_start, ch_cur, ch_readback, ch_state), now)
        self._check_hold(now, is_available(ch_state) or is_available(ch_cur))
        async with self._io:
            await self._control(now)
            sent = await self.charger.reconcile(now)
        self._after_send(now, sent)
        self.publish(now)

    async def _ingest_charger(self, readings: ChargerReadings, now: datetime) -> None:
        """Estado real del cargador: eventos de conexión, enchufado y límite impuesto por el propio cargador."""
        changes = self.charger.read(readings, now)
        for change in changes:
            if change == "plugged":
                self.event("Coche conectado")
                self.last_decision_at = None
            elif change == "unplugged":
                self.event("Coche desconectado")
            elif change == "external_limit":
                ch = self.charger
                self.event(f"El cargador ha limitado la intensidad por su cuenta a {ch.external_limit:g} A "
                           f"(se pidieron {ch.desired_current} A): se respeta sin reenviar la orden", "warning")
            elif change == "external_limit_end":
                self.event("El cargador ya no limita la intensidad por su cuenta")
        await self._track_connectivity(next((c for c in changes if c in ("online", "offline")), None), now)

    def _after_send(self, now: datetime, sent: str | None) -> None:
        if sent or self._decided:
            self._trace(now, sent)
        self._decided = False
        if sent:
            if self.charger.start_blocked:
                self.event("El coche no inicia la carga tras varios intentos (¿batería llena?); "
                           "se reintentará cuando cambie el estado del cargador", "warning")
            else:
                _LOGGER.info("Orden enviada al cargador: %s", sent)

    # ------------------------------------------------------------------ parada por reinicio
    def _check_hold(self, now: datetime, ha_ok: bool) -> None:
        """La parada por reinicio se libera sola cuando Home Assistant lleva un rato operativo."""
        if self.hold_until is None:
            return
        if now >= self.hold_until:
            self._release_hold("caducada")
            return
        if not ha_ok:
            self._hold_ok_since = None
            return
        self._hold_ok_since = self._hold_ok_since or now
        if (now - self._hold_ok_since).total_seconds() >= HOLD_RELEASE_AFTER_S:
            self._release_hold("Home Assistant operativo")

    def _release_hold(self, why: str) -> None:
        if self.hold_until is None:
            return
        self.hold_until = self._hold_ok_since = None
        self.restart_stop = False
        self.event(f"Fin de la parada por reinicio ({why}): la carga se reanuda según el DLB y la lógica solar")
        self.last_decision_at = None
        self._apply(self.now())
        self.wake.set()

    async def shutdown_stop(self) -> None:
        """Antes de parar el addon: detiene la carga para que no quede sin vigilancia y se reanuda al volver."""
        ch = self.charger
        if not (ch.actual_on or (ch.desired_on and ch.online)):
            return
        now = self.now()
        self.hold_until = now + timedelta(minutes=HOLD_MAX_MINUTES)
        self.restart_stop = True
        self.event("Parada del addon: se detiene la carga hasta que vuelva a estar operativo", "warning")
        try:
            await asyncio.wait_for(ch.stop_now(), SHUTDOWN_STOP_TIMEOUT_S)
        except (HAError, TimeoutError) as err:
            _LOGGER.warning("No se pudo detener la carga antes de parar el addon: %s", err)

    def _integrate_ev_power(self, now: datetime) -> tuple[float, tuple[datetime, datetime] | None]:
        """Energía del cargador desde la lectura anterior, por el método del trapecio sobre su potencia."""
        kw = self.powers["ev"]
        prev, self._ev_power_prev = self._ev_power_prev, ((now, kw) if kw is not None else None)
        if prev is None or kw is None:
            return 0.0, None
        t0, kw0 = prev
        hours = (now - t0).total_seconds() / 3600
        # Un hueco largo (addon parado o sensor sin datos) no se rellena con una suposición.
        if hours <= 0 or hours > 3 * self.cfg.poll_interval_seconds / 3600 + 1 / 60:
            return 0.0, None
        return max(0.0, (kw0 + kw) / 2 * hours), (t0, now)

    def _trace(self, now: datetime, sent: str | None) -> None:
        d, ch = self.decision, self.charger
        r = lambda v, n=3: None if v is None else round(v, n)  # noqa: E731
        self.trace.append({
            "t": now.isoformat(timespec="seconds"), "modo": self.mode,
            "hora_kwh": {k: r(v) for k, v in self.acc.items()},
            "potencia_kw": {k: r(v) for k, v in self.powers.items()},
            "decision": None if d is None else {
                "cargar": d.charge, "A": d.current_a, "motivo": d.reason, "saldo_wh": round(d.balance_wh),
                "disponible_wh": round(d.available_wh), "prevision_wh": round(d.forecast_wh),
                "min_restantes": round(d.minutes_left, 1)},
            "cargador": {"online": ch.online, "estado": ch.state_text, "cargando": ch.actual_on,
                         "A_real": ch.actual_current, "deseado": ch.desired_on, "A_deseado": ch.desired_current},
            "orden": sent, "lecturas": self._stamps_raw,
            "dlb": None if self.dlb_out is None else {"tope_A": self.dlb_out.cap, "estado": self.dlb_out.state,
                                                      "casa_kw": self.dlb_out.home_kw, "total_kw": self.dlb_out.total_kw},
        })

    def diagnostics(self) -> dict:
        now = self.now()
        recent = [r.to_dict() for r in self.records if r.start >= now - timedelta(days=14)]
        cfg = {k: (list(v) if isinstance(v, (tuple, frozenset)) else v)
               for k, v in self.cfg.__dict__.items() if k != "tariff_periods"}
        cfg["holidays"] = sorted(str(d) for d in self.cfg.holidays)
        return {"generado": now.isoformat(timespec="seconds"), "version": VERSION, "configuracion": cfg,
                "modo": self.mode, "hora_en_curso": {"inicio": self.hour.isoformat() if self.hour else None,
                                                      **self.acc},
                "horas_cerradas": recent, "eventos": list(self.events), "traza": list(self.trace)}

    def _allocate(self, key: str, delta: float, t0: datetime | None, t1: datetime) -> None:
        """Reparte un incremento entre la hora anterior (si sigue abierta) y la actual,
        en proporción al tiempo que cubre la lectura a cada lado del cambio de hora."""
        if delta <= 0:
            return
        if self.prev is None:
            self.acc[key] += delta
            return
        boundary = self.hour
        if t0 is None or t1 <= t0:
            frac_prev = 1.0 if t1 < boundary else 0.0
        else:
            frac_prev = min(1.0, max(0.0, (boundary - t0) / (t1 - t0)))
        self.prev["acc"][key] += delta * frac_prev
        self.acc[key] += delta * (1.0 - frac_prev)

    async def _track_connectivity(self, change: str | None, now: datetime) -> None:
        c = self.cfg
        if change == "online":
            if self.offline_logged:
                self.event("Cargador reconectado; se reaplica el estado deseado")
                if self.notified_offline:
                    try:
                        await self.ha.dismiss(NOTIFICATION_ID)
                    except HAError:
                        pass
            else:
                self.event("Microcorte del cargador dentro de la tolerancia", "debug")
            self.offline_logged = self.notified_offline = False
            return
        if self.charger.online or self.charger.offline_since is None:
            return
        offline_s = (now - self.charger.offline_since).total_seconds()
        if offline_s >= c.disconnect_tolerance_seconds and not self.offline_logged:
            self.event(f"Cargador sin conexión desde las {self.charger.offline_since:%H:%M}", "warning")
            self.offline_logged = True
        if offline_s >= c.disconnect_notify_minutes * 60 and not self.notified_offline:
            try:
                await self.ha.notify("Solar Charger", "El cargador no responde desde las "
                                     f"{self.charger.offline_since:%H:%M}. Revisa su conexión WiFi.", NOTIFICATION_ID)
                self.notified_offline = True
            except HAError as err:
                _LOGGER.warning("No se pudo crear la notificación: %s", err)

    async def _control(self, now: datetime) -> None:
        # Carga forzada: termina siempre a la hora fijada, aunque haya habido cortes.
        if self.forced and self.forced.is_finished(now):
            self.event(f"Carga forzada finalizada ({self.forced.describe()})")
            self.forced = None
            self.forced_message = "Sin carga programada"
            self.last_decision_at = None
        limit = self.max_current_at(now)
        if self.forced and self.forced.is_active(now):
            self.mode = "Carga forzada"
            amps = max(self.cfg.min_current, min(self.forced.current_a, limit))
            self._request(True, amps, now)
            self.forced_message = f"En curso hasta {self.forced.end:%H:%M} · {amps} A"
            return
        if not self.enabled:
            self.mode = "Manual (control desactivado)"
            self.request = None
            self._last_final, self._was_limited = None, False
            self.charger.release()
            return
        if not self.charger.car_connected:
            self.mode = "Coche desconectado"
            self._request(False, self.request[1] if self.request else self.cfg.min_current, now)
            self.decision = None
            return

        # Cambio de periodo (p. ej. a las 8:00 de un laborable): bajar al instante si se supera el límite.
        if self.request and self.request[0] and self.request[1] > limit:
            self.event(f"Límite de intensidad del periodo: {self.request[1]} → {limit} A")
            self._request(True, limit, now)
        due = (self.last_decision_at is None or
               now - self.last_decision_at >= timedelta(minutes=self.cfg.decision_interval_minutes))
        if not due:
            return
        charging = bool(self.request and self.request[0])
        current = self.request[1] if self.request else self.cfg.min_current
        d = decide(ControlInputs(now, self.acc["gen"], self.acc["home"], self.acc["ev"],
                                 self.powers["gen"], self.powers["home"], charging, current, self.last_switch),
                   replace(self.params, max_current=limit))
        self.decision, self.last_decision_at = d, now
        self._decided = True
        if d.charge != charging or self.request is None:
            self.last_switch = now
            self.event(("Arranque a %d A" % d.current_a if d.charge else "Pausa") + f" · {d.reason}")
        elif d.charge and d.current_a != current:
            self.event(f"Ajuste {current} → {d.current_a} A · {d.reason}")
        self._request(d.charge, d.current_a, now)
        self.mode = "Solar · cargando" if d.charge else "Solar · en pausa"

    # ------------------------------------------------------------------ DLB
    def _request(self, on: bool, amps: int, now: datetime) -> None:
        """Registra lo que piden la carga solar o forzada y lo combina con el techo del DLB."""
        self.request = (on, amps)
        self._apply(now)

    def final_target(self) -> tuple[bool, int] | None:
        """Lo que se pide al cargador: la petición solar/forzada limitada por el DLB y por la parada por reinicio."""
        if self.request is None:
            return None
        on, amps = self.request
        if not on:
            return False, amps
        if self.hold_until is not None:
            return False, self.cfg.min_current
        out = self.dlb_out
        if self.dlb_active and out is None and self._dlb_running:
            return False, self.cfg.min_current
        if self.dlb_active and out is not None:
            if out.paused or out.cap < self.cfg.min_current:
                return False, self.cfg.min_current
            amps = min(amps, out.cap)
        return True, amps

    def _apply(self, now: datetime) -> None:
        final = self.final_target()
        if final is None:
            return
        req = self.request
        limited = bool(req and req[0] and (not final[0] or final[1] < req[1]))
        if final != self._last_final or limited != self._was_limited:
            why = ("parada por reinicio" if self.hold_until is not None
                   else (self.dlb_out.reason if self.dlb_out else ""))
            if limited and not final[0]:
                self.event("DLB: carga pausada" + (f" · {why}" if why else ""))
            elif limited:
                self.event(f"DLB: intensidad limitada a {final[1]} A (se pedían {req[1]} A) · {why}")
            elif self._was_limited:
                self.event("DLB: sin limitación, la carga sigue lo que piden la lógica solar o la carga forzada")
            self._last_final, self._was_limited = final, limited
        self.charger.set_desired(*final)

    async def dlb_tick(self) -> None:
        """Ciclo rápido del DLB: lee la casa y el cargador, recalcula el techo y lo aplica al instante."""
        now = self.now()
        c = self.cfg
        ids = [c.dlb_home_entity or c.home_power_entity, c.charger_power_entity, c.voltage_entity, c.charger_start_entity,
               c.charger_current_entity, c.charger_current_readback_entity, c.charger_state_entity]
        home, ev, volt, ch_start, ch_cur, ch_readback, ch_state = await asyncio.gather(*(self._read(i) for i in ids))
        await self._ingest_charger(ChargerReadings(ch_start, ch_cur, ch_readback, ch_state), now)
        self._check_hold(now, is_available(home))

        home_kw, ev_kw = to_float(home), to_float(ev)
        if ev_kw is not None and abs(ev_kw) > MAX_PLAUSIBLE_KW:
            ev_kw = None
        if home_kw is not None and abs(home_kw) > MAX_PLAUSIBLE_KW:
            home_kw = None
        if c.home_includes_charger and home_kw is not None:
            home_kw = max(0.0, home_kw - (ev_kw or 0.0))
        stamp = _stamp(home) if is_available(home) else None
        age = (now - stamp).total_seconds() if stamp else None
        period = self.power_period_at(now)
        limit_kw = contracted_kw(c, period, now.date())
        volts = to_float(volt, unit_aware=False) if is_available(volt) else None
        charging = bool(self.charger.actual_on or (self.charger.desired_on and self.charger.online))
        final = self.final_target()
        commanded = final[1] if final and final[0] and self.charger.desired_on else None
        out = self.dlb.step(DlbInputs(now, limit_kw, home_kw, age, ev_kw, volts, charging, commanded))
        self.dlb_out = out
        if out.event:
            self.event(out.event + ("" if self.dlb_active else " (solo registro)"),
                       "warning" if out.state in ("Pausado", "Sin datos", "Corrigiendo") else "info")
        self._publish_dlb(now, period, limit_kw)
        if self.dlb_active or self.hold_until is not None:
            async with self._io:
                self._apply(now)
                sent = await self.charger.reconcile(now)
            self._after_send(now, sent)

    def _publish_dlb(self, now: datetime, period: str, limit_kw: float) -> None:
        if not self.pub:
            return
        out, p = self.dlb_out, self.pub.publish_state
        p1, p2 = power_on(self.cfg, now.date())
        p("contracted_power", limit_kw, {"periodo": period, "p1": p1, "p2": p2,
                                         "objetivo_dlb": round(limit_kw - self.cfg.dlb_margin_w / 1000, 3)})
        p("power_period", period)
        p("dlb_enabled", self.dlb_active)
        if out is None:
            return
        final = self.final_target()
        mode = "activo" if self.dlb_active else "solo registro"
        # Solo atributos que cambian poco: los valores en vivo (casa, total, tensión, motivo) cambiarían en cada
        # ciclo y llenarían el historial de HA; están en la traza del addon y en el último evento.
        attrs = {"modo": mode, "periodo": period, "limite_kw": limit_kw, "objetivo_kw": out.target_kw,
                 "caben_a": out.headroom_a, "pide_a": self.request[1] if self.request and self.request[0] else 0,
                 "aplicado_a": final[1] if final and final[0] else 0,
                 "parada_por_reinicio": self.hold_until.strftime("%H:%M") if self.hold_until else "no"}
        p("dlb_state", out.state if self.dlb_active else f"{out.state} (solo registro)", attrs)
        p("dlb_cap", out.cap)
        # Latido: se publica en cada ciclo aunque no cambie; en HA caduca si el addon deja de publicarlo.
        p("dlb_ok", bool(out.valid), force=True)

    # ------------------------------------------------------------------ publicación
    def publish(self, now: datetime) -> None:
        if not self.pub:
            return
        p = self.pub.publish_state
        current = self.current_record()
        closed = self.records + ([self._record(self.prev["hour"], self.prev["acc"])] if self.prev else [])
        stats = compute_stats(closed, current, now, self.cfg.coverage_target_percent)
        d = self.decision
        r1 = lambda v, n=1: None if v is None else round(v, n)  # noqa: E731
        mode = self.mode if self.charger.online else f"{self.mode} · cargador sin conexión"
        if not self.charger.car_connected and not (self.forced and self.forced.is_active(now)):
            reason = f"El cargador indica «{self.charger.state_text}»: no se carga hasta que conectes el coche"
        elif not self.enabled:
            reason = "Control automático desactivado: el addon no envía órdenes al cargador"
        elif self.forced and self.forced.is_active(now):
            reason = f"Carga forzada hasta las {self.forced.end:%H:%M}"
        else:
            reason = d.reason if d else None
        p("mode", mode, {"motivo": reason, "disponible_wh": round(d.available_wh) if d else None,
                         "ultima_decision": self.last_decision_at.isoformat() if self.last_decision_at else None})
        pw = self.powers
        p("power_generation", r1(pw["gen"], 3))
        p("power_home", r1(pw["home"], 3))
        p("power_charger", r1(pw["ev"], 3))
        grid = None if None in pw.values() else pw["home"] + pw["ev"] - pw["gen"]
        p("power_grid", r1(grid, 3))
        p("target_current", self.charger.desired_current if self.charger.desired_on else 0)
        p("hour_balance", round(current.balance * 1000))
        p("hour_forecast", round(d.forecast_wh) if d else None)
        p("hour_minutes_left", round(minutes_left_in_hour(now)))
        p("hour_generation", round(current.gen, 3))
        p("hour_home", round(current.home, 3))
        p("hour_charger", round(current.ev, 3))
        p("coverage_today", r1(stats.coverage_today))
        p("coverage_month", r1(stats.coverage_month))
        p("coverage_year", r1(stats.coverage_year))
        p("coverage_year_projection", r1(stats.coverage_year_projection))
        p("self_consumed_year", round(stats.self_consumed_year, 2))
        p("consumption_year", round(stats.consumption_year, 2))
        p("kwh_to_target", round(stats.kwh_to_target, 1))
        p("ev_today", round(stats.ev_today, 3))
        p("ev_solar_share_today", r1(stats.ev_solar_share_today))
        p("ev_month", round(stats.ev_month, 2))
        p("ev_solar_share_month", r1(stats.ev_solar_share_month))
        p("soc_estimated", r1(self.soc.estimate(self.ev_total)),
          {"ultimo_dato_real": self.soc.anchor_soc, "fecha_dato_real": self.soc.anchor_stamp})
        yesterday = [r for r in closed if r.start.date() == (now - timedelta(days=1)).date()]
        if yesterday:
            ev_solar = sum(r.ev_solar for r in yesterday)
            p("coverage_yesterday", r1(coverage(yesterday)))
            p("ev_solar_yesterday", round(ev_solar, 2))
            p("ev_grid_yesterday", round(sum(r.ev for r in yesterday) - ev_solar, 2))
        # Coste de la energía importada con impuesto eléctrico e IVA, como en la factura.
        taxes = (1 + self.cfg.electricity_tax_percent / 100) * (1 + self.cfg.vat_percent / 100)
        days = daily_history(closed + [current], now, 30, taxes)
        p("daily_history", len(days), {"dias": days, "mes": month_split(closed + [current], now, taxes)})
        self._publish_billing(closed, current, now)
        p("savings_today", round(stats.savings_today, 2))
        p("savings_month", round(stats.savings_month, 2))
        p("savings_year", round(stats.savings_year, 2))
        p("current_price", self._price(now))
        p("forced_status", self.forced_message[:250])
        visible = [e for e in self.events if e["level"] != "debug"] or [{"time": "", "text": "Sin eventos"}]
        p("last_event", f"{visible[0]['time']} {visible[0]['text']}".strip()[:250], {"eventos": list(self.events)[:20]})
        p("charger_online", self.charger.online)
        p("enabled", self.enabled)
        p("stats_view", self.stats_view)
        p("forced_start", self.forced_inputs["start"])
        p("forced_hours", float(self.forced_inputs["hours"]))
        p("forced_current", int(self.forced_inputs["current"]))

    def _publish_billing(self, closed: list[HourRecord], current: HourRecord, now: datetime) -> None:
        """Coste de la factura de hoy, ayer y el mes; valor de la solar y descuento por excedentes."""
        p, cfg = self.pub.publish_state, self.cfg
        year = [r for r in closed if r.start.year == now.year] + [current]
        months: dict[int, list[HourRecord]] = {}
        for r in year:
            months.setdefault(r.start.month, []).append(r)

        def days_of(recs):
            # El término fijo cuenta desde el primer día con datos (no antes de que funcionara el addon).
            first = min(r.start.date() for r in recs)
            last = max(r.start.date() for r in recs)
            return (last - first).days + 1

        today = [r for r in months[now.month] if r.start.date() == now.date()]
        yday = [r for r in closed if r.start.date() == (now - timedelta(days=1)).date()]
        month = months[now.month]
        periods = {"hoy": (today, 1), "ayer": (yday, 1), "mes": (month, days_of(month))}
        for key, name in (("hoy", "cost_today"), ("ayer", "cost_yesterday"), ("mes", "cost_month")):
            recs, days = periods[key]
            if not recs:
                continue
            bill = compute_bill(recs, days, cfg)
            attrs = bill.attributes()
            if key == "mes":
                attrs["desde"] = min(r.start.date() for r in recs).isoformat()
            p(name, round(bill.total, 2), attrs)

        value = {k: solar_value(recs, cfg) for k, (recs, _) in periods.items()}
        value["ano"] = solar_value(year, cfg)
        kwh = {k: sum(r.self_consumed for r in recs) for k, (recs, _) in periods.items()}
        p("solar_value", round(value["mes"], 2), {**{k: round(v, 2) for k, v in value.items()},
                                                 **{f"kwh_{k}": round(v, 2) for k, v in kwh.items()}})

        discount = {k: compensation_effect(recs, days, cfg) if recs else 0.0 for k, (recs, days) in periods.items()}
        discount["ano"] = sum(compensation_effect(recs, days_of(recs), cfg) for recs in months.values())
        p("surplus_discount", round(discount["mes"], 2), {
            **{k: round(v, 2) for k, v in discount.items()},
            "kwh_mes": round(sum(r.grid_export for r in month), 2),
            "linea_factura_mes": round(-sum(r.grid_export * r.compensation for r in month), 2)})

        recent = [r for r in closed if r.start >= now - timedelta(days=40)] + [current]
        fc = month_forecast(recent, now.date(), cfg)
        total = fc.pop("total")
        p("bill_forecast", None if total is None else round(total, 2), fc)

    async def _refresh_datadis(self) -> None:
        """Relee los datos de Datadis (e-data) cada 3 horas; nunca detiene el control."""
        now = self.now()
        if self.datadis_due and now < self.datadis_due:
            return
        self.datadis_due = now + timedelta(hours=3)
        try:
            self.datadis = await asyncio.wait_for(datadis.fetch(self.ha, now, self.tz,
                                                                  generation_id=self.cfg.generation_energy_entity), 60)
        except (HAError, TimeoutError) as err:
            self.datadis.error = str(err)
            self.datadis_due = now + timedelta(minutes=30)
            _LOGGER.warning("No se pudieron leer los datos de Datadis: %s", err)
        self._publish_datadis(now)

    def _publish_datadis(self, now: datetime) -> None:
        if not self.pub:
            return
        closed = self.records + ([self._record(self.prev["hour"], self.prev["acc"])] if self.prev else [])
        pct, attrs = self.datadis.compare(closed, now, self.tz)
        p1, p2 = power_on(self.cfg, self.now().date())
        attrs["potencia_contratada"] = {"p1": p1, "p2": p2}
        self.pub.publish_state("datadis_check", pct, attrs)

        # Factura con el consumo del contador: mes en curso (con detalle por día) y mes anterior.
        price_at = lambda when: self.tariff.price_at(when) or 0.0  # noqa: E731
        prev_month = (now.replace(day=1) - timedelta(days=1)).date()
        args = (self.datadis.hourly, closed)
        gen = self.datadis.generation
        current = datadis.month_bill(*args, now.date(), now, self.cfg, price_at, self.tz, generation=gen)
        previous = datadis.month_bill(*args, prev_month, now, self.cfg, price_at, self.tz, daily=False, generation=gen)
        self.pub.publish_state("datadis_bill", current["total"] if current else None,
                               {"actual": current, "anterior": previous, "error": self.datadis.error})

    async def _dlb_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self.dlb_tick()
            except Exception:  # noqa: BLE001 - un ciclo fallido no debe detener el DLB
                _LOGGER.exception("Error en el ciclo del DLB")
            try:
                await asyncio.wait_for(stop.wait(), self.cfg.dlb_interval_seconds)
            except TimeoutError:
                pass

    async def run(self, stop: asyncio.Event) -> None:
        save_every = max(1, 300 // self.cfg.poll_interval_seconds)
        tick = 0
        self._dlb_running = True
        dlb_task = asyncio.ensure_future(self._dlb_loop(stop))
        try:
            await self._run(stop, save_every, tick)
        finally:
            self._dlb_running = False
            dlb_task.cancel()
            try:
                await dlb_task
            except asyncio.CancelledError:
                pass

    async def _run(self, stop: asyncio.Event, save_every: int, tick: int) -> None:
        while not stop.is_set():
            commanded = self.wake.is_set()
            self.wake.clear()
            try:
                await self.poll()
            except Exception:  # noqa: BLE001 - el addon no debe detenerse por un ciclo fallido
                _LOGGER.exception("Error en el ciclo de control")
            tick += 1
            await self._refresh_datadis()
            if commanded or tick % save_every == 0:
                try:
                    save_state(self.snapshot())
                except OSError as err:
                    _LOGGER.error("No se pudo guardar el estado: %s", err)
            # Espera al siguiente ciclo, o despierta antes si llega una orden desde HA.
            waiter = asyncio.ensure_future(self.wake.wait())
            stopper = asyncio.ensure_future(stop.wait())
            await asyncio.wait({waiter, stopper}, timeout=self.cfg.poll_interval_seconds,
                               return_when=asyncio.FIRST_COMPLETED)
            waiter.cancel()
            stopper.cancel()
        save_state(self.snapshot())
