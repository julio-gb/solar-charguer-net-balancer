"""DLB virtual: techo dinámico de intensidad para que casa + coche no superen la potencia contratada.

Idea: el contador mide casa + coche, pero la potencia de la casa se mide aparte (Shelly), así que lo
que cabe para el coche depende solo de la casa y no de lo que haga el cargador:

    intensidad máxima = (potencia contratada − margen − potencia de la casa) / tensión

Esa pre-alimentación (feed-forward) no oscila aunque el cargador tarde en obedecer. Se completa con:
- bajada inmediata y subida solo cuando el margen se ha mantenido `up_hold_s`;
- pausa cuando no caben ni los amperios mínimos (tras `pause_delay_s`) y reanudación solo tras
  `resume_hold_s` de margen sostenido;
- lazo cerrado: si el coche consume más de lo que se le permite (no obedece) y el total supera el
  objetivo, se baja el techo por debajo de lo que consume;
- sin datos fiables de la casa, se pausa (tras `data_max_age_s`), nunca se supone que hay margen.

El DLB solo limita: nunca arranca la carga ni sube por encima de lo que piden la carga solar o forzada.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta

# Tensiones plausibles de la red; fuera de este rango la lectura se descarta.
V_MIN, V_MAX = 180.0, 260.0
CLOSED_LOOP_GRACE_S = 30  # tiempo que se le da al cargador para obedecer una orden
CLOSED_LOOP_RELEASE_S = 60  # sin exceso durante este tiempo, se libera la corrección del lazo cerrado


@dataclass(frozen=True)
class DlbParams:
    min_current: int = 6
    max_current: int = 32
    margin_kw: float = 0.06
    voltage_high: float = 230.0  # suelo de la tensión con la que se calculan los amperios que caben
    voltage_low: float = 221.0  # techo de la tensión con la que se calculan los amperios a quitar
    pause_delay_s: int = 10
    up_hold_s: int = 60
    resume_hold_s: int = 180
    data_max_age_s: int = 90


@dataclass
class DlbInputs:
    now: datetime
    limit_kw: float | None  # potencia contratada del periodo
    home_kw: float | None  # potencia de la casa sin el cargador
    home_age_s: float | None  # antigüedad de esa lectura
    ev_kw: float | None  # potencia del cargador
    voltage: float | None  # tensión real (V), si se conoce
    charging: bool  # el cargador está (o debería estar) cargando
    commanded_a: int | None = None  # intensidad que se le ha ordenado al cargador ahora mismo


@dataclass
class DlbOutput:
    cap: int  # intensidad máxima permitida (A); 0 si la carga debe estar pausada
    paused: bool
    state: str  # corto: "Libre", "Limitando", "Pausado", "Sin datos"
    reason: str
    valid: bool  # hay datos fiables de la casa
    target_kw: float | None = None
    home_kw: float | None = None
    ev_kw: float | None = None
    total_kw: float | None = None
    headroom_a: int | None = None  # amperios que caben según la casa (pre-alimentación), sin histéresis
    voltage_used: float | None = None
    event: str | None = None  # frase para el registro de eventos cuando algo relevante cambia


class Dlb:
    def __init__(self, params: DlbParams):
        self.p = params
        self.cap: int | None = None  # techo aplicado (con histéresis)
        self.paused = False
        self.paused_since: datetime | None = None
        self.low_since: datetime | None = None
        self.invalid_since: datetime | None = None
        self.window: deque[tuple[datetime, int]] = deque()
        self.loop_cap: int | None = None
        self.loop_over_since: datetime | None = None
        self.loop_clear_since: datetime | None = None
        self.cap_changed_at: datetime | None = None  # último cambio del techo o de la orden al cargador
        self._last_cmd: int | None = None
        self.last_state = ""

    # ------------------------------------------------------------------ utilidades
    def _volts(self, v: float | None) -> float:
        return v if v is not None and V_MIN <= v <= V_MAX else self.p.voltage_high

    def _min_over(self, now: datetime, seconds: int) -> int | None:
        """Mínimo del techo de pre-alimentación durante los últimos `seconds`, si hay muestras de todo ese tramo.

        Cada muestra vale hasta la siguiente, así que cuenta también la última anterior al inicio del tramo.
        """
        start = now - timedelta(seconds=seconds)
        if not self.window or self.window[0][0] > start:
            return None
        values, last_before = [], None
        for t, cap in self.window:
            if t < start:
                last_before = cap
            else:
                values.append(cap)
        if last_before is not None:
            values.append(last_before)
        return min(values) if values else None

    def _trim(self, now: datetime) -> None:
        keep = timedelta(seconds=max(self.p.up_hold_s, self.p.resume_hold_s) + 10)
        while len(self.window) > 1 and self.window[1][0] <= now - keep:
            self.window.popleft()

    def _out(self, state: str, reason: str, valid: bool, **extra) -> DlbOutput:
        cap = 0 if self.paused else int(self.cap if self.cap is not None else self.p.min_current)
        event = None
        label = "Pausado" if self.paused else state
        if label != self.last_state:
            event = f"DLB: {label} · {reason}"
            self.last_state = label
        return DlbOutput(cap=cap, paused=self.paused, state=label, reason=reason, valid=valid, event=event, **extra)

    # ------------------------------------------------------------------ paso
    def step(self, inp: DlbInputs) -> DlbOutput:
        p, now = self.p, inp.now
        limit = inp.limit_kw
        data_ok = (inp.home_kw is not None and inp.home_age_s is not None and inp.home_age_s <= p.data_max_age_s
                   and limit is not None and limit > 0)
        if not data_ok:
            return self._no_data(inp)
        self.invalid_since = None

        volts = self._volts(inp.voltage)
        v_up = max(volts, p.voltage_high)
        v_down = min(volts, p.voltage_low)
        target = limit - p.margin_kw
        ev_kw = inp.ev_kw if inp.ev_kw is not None else 0.0
        total = inp.home_kw + ev_kw
        ff = int(max(0.0, round((target - inp.home_kw) * 1000.0)) // v_up)  # en vatios enteros: sin ruido de coma flotante
        ff = min(ff, p.max_current)

        # Lazo cerrado: el coche consume más de lo que se le ha ordenado y el total supera el objetivo
        # (no obedece). Se baja la orden tanto como sobra, suponiendo una respuesta lineal.
        eff = ff
        if inp.commanded_a != self._last_cmd:
            self._last_cmd, self.cap_changed_at = inp.commanded_a, now
        if inp.charging and inp.ev_kw is not None and inp.commanded_a is not None:
            amps_now = inp.ev_kw * 1000.0 / max(volts, 1.0)
            excess = total - target
            disobeys = not self.paused and amps_now > inp.commanded_a + 1.5
            settled = self.cap_changed_at is None or (now - self.cap_changed_at).total_seconds() >= CLOSED_LOOP_GRACE_S
            if excess > 0 and disobeys and settled:
                self.loop_clear_since = None
                if self.loop_over_since is None:
                    self.loop_over_since = now
                if (now - self.loop_over_since).total_seconds() >= CLOSED_LOOP_GRACE_S:
                    new = max(0, int(math.floor(inp.commanded_a - excess * 1000.0 / v_down)))
                    if self.loop_cap is None or new < self.loop_cap:
                        self.loop_cap = new
                        self.loop_over_since = now
            else:
                self.loop_over_since = None
                if self.loop_cap is not None:
                    if excess <= 0:
                        self.loop_clear_since = self.loop_clear_since or now
                        if (now - self.loop_clear_since).total_seconds() >= CLOSED_LOOP_RELEASE_S:
                            self.loop_cap = self.loop_clear_since = None
                    else:
                        self.loop_clear_since = None
        elif self.loop_cap is not None and not inp.charging:
            self.loop_cap = self.loop_over_since = self.loop_clear_since = None
        if self.loop_cap is not None:
            eff = min(eff, self.loop_cap)

        self.window.append((now, eff))
        self._trim(now)
        extra = dict(target_kw=round(target, 3), home_kw=round(inp.home_kw, 3), ev_kw=round(ev_kw, 3),
                     total_kw=round(total, 3), headroom_a=eff, voltage_used=round(volts, 1))

        # Techo con histéresis: baja al instante, sube solo si el margen se ha mantenido.
        previous = self.cap
        if self.cap is None or eff < self.cap:
            self.cap = eff
        elif eff > self.cap:
            held = self._min_over(now, p.up_hold_s)
            if held is not None:
                self.cap = max(self.cap, held)
        if self.cap != previous:
            self.cap_changed_at = now

        # Pausa y reanudación.
        if not self.paused:
            if self.cap < p.min_current:
                self.low_since = self.low_since or now
                if (now - self.low_since).total_seconds() >= p.pause_delay_s:
                    self.paused, self.paused_since = True, now
                    return self._out("Pausado", f"la casa deja solo {eff} A (<{p.min_current} A) para el coche",
                                     True, **extra)
                # Durante la espera se mantiene el mínimo: una punta breve no debe abrir el contactor.
                self.cap = p.min_current
                return self._out("Activo", f"mínimo {p.min_current} A mientras se confirma el exceso", True, **extra)
            self.low_since = None
        else:
            held = self._min_over(now, p.resume_hold_s)
            if held is not None and held >= p.min_current:
                self.paused, self.paused_since, self.low_since = False, None, None
                self.cap = held
                self.cap_changed_at = now
                return self._out("Activo", f"margen sostenido: caben {held} A", True, **extra)
            return self._out("Pausado", f"la casa deja {eff} A; espera {p.resume_hold_s // 60} min de margen "
                             f"para {p.min_current} A", True, **extra)

        if self.loop_cap is not None:
            return self._out("Corrigiendo", f"el cargador no obedece: techo {self.cap} A", True, **extra)
        return self._out("Activo", f"casa {inp.home_kw:.2f} kW: caben {self.cap} A", True, **extra)

    def _no_data(self, inp: DlbInputs) -> DlbOutput:
        now, p = inp.now, self.p
        self.window.clear()
        self.loop_cap = self.loop_over_since = self.loop_clear_since = None
        self.invalid_since = self.invalid_since or now
        waited = (now - self.invalid_since).total_seconds()
        stale = inp.home_age_s is not None and inp.home_age_s > p.data_max_age_s
        # Una lectura congelada ya lleva más de `data_max_age_s` sin cambiar: se pausa de inmediato.
        if (stale or waited >= p.data_max_age_s) and not self.paused:
            self.paused, self.paused_since = True, now
        if inp.limit_kw is None or inp.limit_kw <= 0:
            reason = "sin potencia contratada"
        elif inp.home_kw is None or inp.home_age_s is None:
            reason = "sin potencia de la casa"
        else:
            reason = f"la lectura de la casa tiene {inp.home_age_s:.0f} s"
        return self._out("Sin datos", reason, False)
