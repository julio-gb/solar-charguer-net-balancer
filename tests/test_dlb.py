"""DLB virtual: núcleo de cálculo, integración con el servicio, regla de cesión y parada por reinicio."""
import json
from datetime import datetime, timedelta

from solar_balancer.charger import Charger
from solar_balancer.dlb import Dlb, DlbInputs, DlbParams
from solar_balancer.forced import ForcedCharge
from solar_balancer.mqtt_bridge import BY_KEY, MqttBridge
from solar_balancer.service import Balancer

from helpers import make_config
from test_charger_service import BENY, TZ, BenyHA, Clock, beny_read, run


# --------------------------------------------------------------------------- núcleo
class Rig:
    """Alimenta el DLB con lecturas cada 5 s."""

    def __init__(self, **params):
        self.dlb = Dlb(DlbParams(**params))
        self.t = datetime(2026, 12, 19, 19, 50, tzinfo=TZ)

    def feed(self, home, secs, ev=0.0, charging=True, volts=226.0, limit=3.9, age=2.0, commanded=None):
        out = None
        for _ in range(secs // 5):
            self.t += timedelta(seconds=5)
            out = self.dlb.step(DlbInputs(self.t, limit, home, age, ev, volts, charging, commanded))
        return out


def test_cap_is_what_fits_beside_the_house():
    rig = Rig()
    # Anoche: casa 0,28 kW y valle de 3,9 kW -> (3,9 - 0,06 - 0,28) / 0,230 = 15,5 -> 15 A.
    assert rig.feed(0.28, 10).cap == 15
    # La cocina sube la casa a 1,83 kW: caben (3,84 - 1,83) / 0,230 = 8,7 -> 8 A, al instante.
    out = rig.feed(1.83, 5)
    assert out.cap == 8 and not out.paused and out.total_kw == 1.83


def test_punta_has_less_room_than_valle():
    assert Rig().feed(0.3, 10, limit=3.5).cap == 13        # (3,44 - 0,3) / 0,230
    assert Rig().feed(0.3, 10, limit=3.9).cap == 15


def test_uses_the_unfavourable_voltage_for_what_fits():
    # A 221 V cada amperio da menos kW, pero el cálculo de lo que cabe usa como mínimo 230 V (no se pasa).
    assert Rig().feed(0.3, 10, volts=221.0).cap == Rig().feed(0.3, 10, volts=230.0).cap == 15
    assert Rig().feed(0.3, 10, volts=240.0).cap == 14      # una red más alta consume más por amperio
    assert Rig().feed(0.3, 10, volts=None).cap == 15       # sin lectura, la tensión fija
    assert Rig().feed(0.3, 10, volts=12.0).cap == 15       # lectura absurda: se descarta


def test_going_up_requires_a_sustained_margin():
    rig = Rig()
    rig.feed(1.83, 10)
    assert rig.feed(1.83, 5).cap == 8
    assert rig.feed(0.28, 50).cap == 8                     # la casa ya consume poco, pero aún no hay margen sostenido
    assert rig.feed(0.28, 20).cap == 15                    # tras >60 s sube de golpe


def test_a_new_peak_during_the_hold_restarts_it():
    rig = Rig()
    rig.feed(1.83, 10)
    rig.feed(0.28, 50)
    rig.feed(1.0, 5)                                       # pico: baja de nuevo al instante
    assert rig.feed(0.28, 55).cap < 15
    assert rig.feed(0.28, 20).cap == 15


def test_brief_peak_does_not_open_the_contactor():
    rig = Rig()
    rig.feed(0.3, 10)
    out = rig.feed(2.9, 5)                                  # un hervidor: 5 s sin caber ni 6 A
    assert not out.paused and out.cap == 6
    out = rig.feed(0.3, 10)
    assert not out.paused


def test_pause_when_even_the_minimum_does_not_fit_and_resume_after_hold():
    rig = Rig()
    rig.feed(0.3, 10)
    out = rig.feed(2.6, 30)                                 # (3,84 - 2,6) / 0,230 = 5,4 -> 5 A < 6 A
    assert out.paused and out.cap == 0 and "5 A" in out.reason
    assert rig.feed(0.3, 170).paused                        # 3 min de margen aún no se han cumplido
    out = rig.feed(0.3, 20)
    assert not out.paused and out.cap >= 6
    assert "margen sostenido" in out.reason


def test_resume_needs_the_whole_window_not_just_the_last_sample():
    rig = Rig()
    rig.feed(2.6, 30)                                       # pausa
    rig.feed(0.3, 150)
    rig.feed(2.6, 5)                                        # el margen se rompe a mitad de la espera
    assert rig.feed(0.3, 170).paused
    assert not rig.feed(0.3, 20).paused


def test_stale_home_reading_pauses_at_once_and_resume_is_slow():
    rig = Rig()
    rig.feed(0.3, 10)
    out = rig.feed(0.3, 5, age=120.0)                       # lectura congelada: no se supone que hay margen
    assert out.paused and not out.valid and out.state == "Pausado"
    rig.feed(0.3, 170)
    assert rig.dlb.paused
    assert not rig.feed(0.3, 20).paused


def test_missing_home_reading_waits_before_pausing():
    rig = Rig()
    rig.feed(0.3, 10)
    for _ in range(10):                                     # 50 s sin dato (p. ej. un microcorte de HA)
        rig.t += timedelta(seconds=5)
        out = rig.dlb.step(DlbInputs(rig.t, 3.9, None, None, 0.0, 226.0, True))
    assert not out.paused and not out.valid
    for _ in range(10):
        rig.t += timedelta(seconds=5)
        out = rig.dlb.step(DlbInputs(rig.t, 3.9, None, None, 0.0, 226.0, True))
    assert out.paused and out.state == "Pausado"


def test_no_contracted_power_means_no_data():
    out = Rig().feed(0.3, 10, limit=None)
    assert not out.valid


def test_cap_never_exceeds_the_absolute_maximum():
    assert Rig(max_current=10).feed(0.1, 10).cap == 10


def test_closed_loop_lowers_the_order_when_the_car_ignores_it():
    rig = Rig()
    # Casa 0,3 kW; el cargador está ordenado a 14 A pero consume 4,5 kW (≈19,9 A) y no baja.
    out = rig.feed(0.3, 30, ev=4.5, commanded=14)
    assert out.cap == 15 and out.state == "Activo"
    out = rig.feed(0.3, 40, ev=4.5, commanded=14)
    assert out.state == "Corrigiendo" and out.cap < 14      # 14 - (4,8 - 3,84) / 0,221 = 9,6 -> 9 A
    assert out.cap == 9


def test_closed_loop_ignores_a_charger_that_obeys():
    rig = Rig()
    out = rig.feed(0.3, 120, ev=3.2, commanded=14)          # consume lo ordenado y el total (3,5 kW) cabe en 3,84
    assert out.state == "Activo" and rig.dlb.loop_cap is None


def test_closed_loop_releases_after_a_quiet_minute():
    rig = Rig()
    rig.feed(0.3, 80, ev=4.5, commanded=14)
    assert rig.dlb.loop_cap is not None
    rig.feed(0.3, 70, ev=3.0, commanded=9)
    assert rig.dlb.loop_cap is None


# --------------------------------------------------------------------------- servicio
def make_service(home_kw=0.3, ev_kw=0.0, state="charging", **cfg_over):
    ha = BenyHA(state=state)
    t = datetime(2026, 12, 19, 19, 53, 0, tzinfo=TZ)                  # sábado: P2 (3,9 kW)
    ha.stamp = t.isoformat()
    sensors = [("sensor.pv_power", 0.0, "kW"), ("sensor.home_power", home_kw, "kW"), ("sensor.ev_power", ev_kw, "kW"),
               ("sensor.pv_energy", 10.0, "kWh"), ("sensor.home_energy", 5.0, "kWh"), ("sensor.ev_energy", 2.0, "kWh"),
               ("sensor.volts", 226, "V")]
    for e, v, u in sensors:
        ha.set(e, v, u, stamp=ha.stamp)
    ha.states["sensor.b_cur"]["state"] = "14"
    ha.states["number.b_cur"]["state"] = "14"
    cfg = make_config(charger_start_entity="button.b_start", charger_stop_entity="button.b_stop",
                      charger_current_entity="number.b_cur", charger_current_apply_entity="button.b_send",
                      charger_current_readback_entity="sensor.b_cur", charger_state_entity="sensor.b_state",
                      voltage_entity="sensor.volts", contracted_power_p1_kw=3.5, contracted_power_p2_kw=3.9,
                      charger_energy_source="contador", **cfg_over)
    b = Balancer(cfg, ha, TZ)
    b.now = Clock(t)
    return b, ha


def start_forced(b, amps=14):
    b.forced = ForcedCharge(b.now.t - timedelta(minutes=5), b.now.t + timedelta(hours=2), amps)


def refresh(ha, b, **values):
    ha.stamp = b.now.t.isoformat()
    for entity, (value, unit) in values.items():
        ha.set(entity, value, unit, stamp=ha.stamp)
    for entity in ("sensor.pv_power", "sensor.ev_power", "sensor.volts", "sensor.home_power"):
        if entity not in values:
            ha.states[entity]["last_updated"] = ha.stamp


def tick(b, ha, secs=5, **values):
    b.now.t += timedelta(seconds=secs)
    refresh(ha, b, **values)
    run(b.dlb_tick())


def test_dlb_limits_a_forced_charge_when_the_kitchen_comes_on():
    b, ha = make_service()
    start_forced(b, 14)
    run(b.poll())
    run(b.dlb_tick())
    assert b.request == (True, 14) and b.charger.desired_current == 14      # la casa gasta poco: caben 15 A
    tick(b, ha, **{"sensor.home_power": (1.83, "kW")})
    assert b.request == (True, 14)                                          # lo pedido no cambia…
    assert b.charger.desired_on and b.charger.desired_current == 8          # …lo aplicado sí
    assert ("number", "set_value", "number.b_cur") in ha.calls
    assert ha.states["number.b_cur"]["state"] == "8"
    assert any("limitada a 8 A" in e["text"] for e in b.events)


def test_dlb_in_record_only_mode_does_not_touch_the_charger():
    b, ha = make_service()
    start_forced(b, 14)
    b.handle_command("dlb_enabled", "OFF")
    run(b.poll())
    ha.calls.clear()
    tick(b, ha, **{"sensor.home_power": (2.6, "kW")})
    tick(b, ha, 20, **{"sensor.home_power": (2.6, "kW")})
    assert b.dlb_out.paused and b.charger.desired_current == 14 and b.charger.desired_on
    assert ha.calls == []
    b.handle_command("dlb_enabled", "ON")
    assert not b.charger.desired_on                                         # al activarlo, aplica el techo


def test_dlb_pause_stops_the_charger_and_leaves_the_solar_request_alone():
    b, ha = make_service()
    run(b.poll())
    run(b.dlb_tick())
    b.request = (True, 14)
    b.last_switch = b.now.t - timedelta(hours=1)
    last_switch = b.last_switch
    tick(b, ha, **{"sensor.home_power": (2.6, "kW")})
    tick(b, ha, 20, **{"sensor.home_power": (2.6, "kW")})
    assert b.dlb_out.paused
    assert b.charger.desired_on is False
    assert ("button", "press", "button.b_stop") in ha.calls
    assert b.request == (True, 14) and b.last_switch == last_switch         # la petición solar no se toca
    # Pasa la punta, y tras 3 min de margen la carga vuelve sola a lo que pide la lógica solar.
    for _ in range(40):
        tick(b, ha, **{"sensor.home_power": (0.3, "kW")})
    assert not b.dlb_out.paused and b.charger.desired_on and b.charger.desired_current == 14
    assert ("button", "press", "button.b_start") in ha.calls


def test_nothing_starts_until_the_dlb_has_a_first_result():
    b, ha = make_service()
    b._dlb_running = True                                                   # el ciclo rápido acaba de arrancar
    start_forced(b, 14)
    run(b.poll())
    assert b.final_target() == (False, 6) and b.charger.desired_on is False
    run(b.dlb_tick())
    assert b.final_target() == (True, 14)


def test_dlb_works_with_the_solar_decision_too():
    b, ha = make_service(home_kw=0.3, strategy="prevision", surplus_factor=1.0)
    b.now.t = datetime(2026, 12, 19, 12, 20, 0, tzinfo=TZ)                  # fuera de la ventana final de la hora
    refresh(ha, b)
    ha.set("sensor.pv_power", 6.0, "kW", stamp=ha.stamp)                    # mucho sol: la lógica solar pide el máximo
    run(b.poll())
    run(b.dlb_tick())
    assert b.mode.startswith("Solar") and b.request[0]
    wanted = b.request[1]
    assert wanted >= 14
    tick(b, ha, **{"sensor.home_power": (2.0, "kW")})                       # caben (3,84 - 2,0) / 0,230 = 8 A
    assert b.request == (True, wanted) and b.charger.desired_current == 8


def test_period_change_applies_the_punta_limit_at_once():
    b, ha = make_service(home_kw=0.3)
    b.now.t = datetime(2026, 12, 18, 7, 59, 40, tzinfo=TZ)                  # viernes, 7:59:40: valle
    start_forced(b, 16)
    ha.stamp = b.now.t.isoformat()
    run(b.poll())
    tick(b, ha, 0)
    assert b.charger.desired_current == 15
    b.now.t = datetime(2026, 12, 18, 8, 0, 5, tzinfo=TZ)                    # 8:00: punta, 3,5 kW
    refresh(ha, b)
    run(b.poll())
    run(b.dlb_tick())
    assert b.charger.desired_current == 13                                  # (3,44 - 0,3) / 0,230


def test_hold_stops_the_charge_and_releases_when_home_assistant_is_back():
    b, ha = make_service()
    start_forced(b, 12)
    run(b.poll())
    run(b.dlb_tick())
    assert b.charger.desired_on
    b.handle_command("hold_restart", "PRESS")
    assert b.hold_until and b.final_target() == (False, 6)
    run(b.poll())
    assert ("button", "press", "button.b_stop") in ha.calls
    for _ in range(14):                                                     # 14 × 5 s: aún no hay 90 s seguidos
        tick(b, ha)
    assert b.hold_until is not None
    for _ in range(6):
        tick(b, ha)
    assert b.hold_until is None
    assert b.charger.desired_on                                             # se reanuda por el camino normal


def test_hold_is_not_released_while_home_assistant_is_unreachable():
    b, ha = make_service()
    start_forced(b, 12)
    run(b.poll())
    b.handle_command("hold_restart", "PRESS")
    real = ha.get_state

    async def down(entity_id):                                              # HA apagado: ninguna lectura responde
        return None

    ha.get_state = down
    for _ in range(30):
        tick(b, ha)
    assert b.hold_until is not None
    ha.get_state = real
    b.now.t += timedelta(minutes=25)                                        # y caduca sola
    refresh(ha, b)
    run(b.dlb_tick())
    assert b.hold_until is None


def test_shutdown_stops_the_charge_and_the_hold_survives_a_restart():
    b, ha = make_service()
    start_forced(b, 12)
    run(b.poll())
    run(b.dlb_tick())
    ha.states["sensor.b_state"]["state"] = "charging"
    b.charger.actual_on = True
    run(b.shutdown_stop())
    assert ("button", "press", "button.b_stop") in ha.calls
    snap = b.snapshot()
    assert snap["hold_until"] and snap["restart_stop"]
    b2, ha2 = make_service()
    b2.restore(json.loads(json.dumps(snap)), b.now.t)
    assert b2.hold_until is not None and any("parada por reinicio" in e["text"] for e in b2.events)


def test_shutdown_does_nothing_when_not_charging():
    b, ha = make_service(state="standby")
    run(b.poll())
    ha.calls.clear()
    run(b.shutdown_stop())
    assert ha.calls == [] and b.hold_until is None


def test_dlb_mode_survives_a_restart():
    b, ha = make_service()
    b.handle_command("dlb_enabled", "OFF")
    b2, _ = make_service()
    b2.restore(json.loads(json.dumps(b.snapshot())), b.now.t)
    assert b2.dlb_active is False


class Pub:
    def __init__(self):
        self.sent = {}

    def publish_state(self, key, value, attributes=None, force=False):
        self.sent[key] = (value, attributes, force)


def test_dlb_publishes_its_state_and_a_heartbeat():
    b, ha = make_service()
    b.pub = Pub()
    run(b.poll())
    run(b.dlb_tick())
    sent = b.pub.sent
    assert sent["dlb_ok"] == (True, None, True)                              # latido forzado en cada ciclo
    assert sent["dlb_state"][0] == "Activo" and sent["dlb_cap"][0] == 15
    assert sent["contracted_power"][0] == 3.9 and sent["contracted_power"][1]["periodo"] == "P2"
    assert sent["contracted_power"][1]["p1"] == 3.5 and sent["power_period"][0] == "P2"
    tick(b, ha, 5, **{"sensor.home_power": (4.0, "kW")})
    assert sent["dlb_ok"][0] is True


def test_missing_home_data_publishes_a_failed_heartbeat():
    b, ha = make_service()
    b.pub = Pub()
    del ha.states["sensor.home_power"]
    run(b.dlb_tick())
    assert b.pub.sent["dlb_ok"][0] is False and b.pub.sent["dlb_state"][0] == "Sin datos"


def test_the_period_is_published_for_ha_from_the_tariff():
    b, ha = make_service()
    b.pub = Pub()
    b.now.t = datetime(2026, 12, 21, 9, 0, 0, tzinfo=TZ)                    # lunes por la mañana: punta
    refresh(ha, b)
    run(b.dlb_tick())
    assert b.pub.sent["contracted_power"][0] == 3.5 and b.pub.sent["power_period"][0] == "P1"


# --------------------------------------------------------------------------- regla de cesión al cargador
def yield_rig():
    ha = BenyHA(state="charging")
    ha.states["number.b_cur"]["state"] = "14"
    ha.states["sensor.b_cur"]["state"] = "14"
    ch = Charger(ha, BENY)
    now = datetime(2026, 12, 19, 19, 53, 0, tzinfo=TZ)
    ch.set_desired(True, 14)
    beny_read(ha, ch, now)
    return ha, ch, now


def test_charger_yields_when_its_own_dlb_lowers_the_current():
    ha, ch, now = yield_rig()
    assert ch.in_sync() and ch._reached
    ha.states["sensor.b_cur"]["state"] = "12"                               # la caja física baja la corriente
    events = beny_read(ha, ch, now + timedelta(seconds=60))
    assert events == ["external_limit"] and ch.external_limit == 12
    ha.calls.clear()
    assert ch.in_sync() and run(ch.reconcile(now + timedelta(seconds=61))) is None and ha.calls == []


def test_charger_does_not_yield_to_the_lag_of_its_own_order():
    ha, ch, now = yield_rig()
    ch.set_desired(True, 10)
    run(ch.reconcile(now))                                                   # envía 10 A…
    ha.states["sensor.b_cur"]["state"] = "14"                                # …pero el cargador aún marca 14
    assert beny_read(ha, ch, now + timedelta(seconds=5)) == []
    assert ch.external_limit is None


def test_charger_retries_after_the_yield_expires_and_obeys_lower_orders():
    ha, ch, now = yield_rig()
    ha.states["sensor.b_cur"]["state"] = "12"
    beny_read(ha, ch, now + timedelta(seconds=60))
    ch.set_desired(True, 9)                                                  # el DLB virtual baja más: se envía
    assert not ch.in_sync() and run(ch.reconcile(now + timedelta(seconds=61))) == "9 A"
    ha, ch, now = yield_rig()
    ha.states["sensor.b_cur"]["state"] = "12"
    beny_read(ha, ch, now + timedelta(seconds=60))
    assert ch.external_limit == 12
    assert beny_read(ha, ch, now + timedelta(seconds=400)) == ["external_limit_end"]
    assert not ch.in_sync()                                                  # pasado el tiempo, se vuelve a intentar


def test_charger_stops_yielding_when_the_limit_is_released():
    ha, ch, now = yield_rig()
    ha.states["sensor.b_cur"]["state"] = "12"
    beny_read(ha, ch, now + timedelta(seconds=60))
    ha.states["sensor.b_cur"]["state"] = "14"
    assert beny_read(ha, ch, now + timedelta(seconds=70)) == ["external_limit_end"] and ch.in_sync()


def test_a_charger_that_never_reached_the_order_is_not_treated_as_limited():
    # Un coche que se limita solo a 10 A: se sigue reintentando con el retardo habitual.
    ha, ch, now = yield_rig()
    ha.states["sensor.b_cur"]["state"] = "10"
    ch._reached = False
    assert beny_read(ha, ch, now + timedelta(seconds=120)) == []
    assert not ch.in_sync()


def test_service_logs_the_chargers_own_limit_once():
    b, ha = make_service()
    start_forced(b, 14)
    run(b.poll())
    run(b.dlb_tick())
    ha.states["sensor.b_cur"]["state"] = "14"
    run(b.poll())
    assert b.charger._reached
    tick(b, ha, 60)
    ha.states["sensor.b_cur"]["state"] = "12"
    tick(b, ha, 10)
    tick(b, ha, 10)
    texts = [e["text"] for e in b.events if "por su cuenta" in e["text"]]
    assert len(texts) == 1 and "12 A" in texts[0]


# --------------------------------------------------------------------------- MQTT
def test_discovery_of_the_new_entities():
    bridge = MqttBridge.__new__(MqttBridge)
    bridge._number_limits = {}
    disc = bridge._discovery(BY_KEY["dlb_ok"])
    assert disc["expire_after"] == 60 and disc["availability_topic"] == "solar_charger_balancer/status"
    power = bridge._discovery(BY_KEY["contracted_power"])
    assert "availability_topic" not in power and "always_available" not in power
    assert bridge._discovery(BY_KEY["power_period"]).get("availability_topic") is None
    assert bridge._discovery(BY_KEY["hold_restart"])["command_topic"].endswith("hold_restart/set")
    assert BY_KEY["dlb_enabled"].component == "switch"


# --------------------------------------------------------------------------- bucle completo
def test_run_starts_the_fast_dlb_loop_and_stops_cleanly(monkeypatch):
    import asyncio

    from solar_balancer.ha_client import HAError

    monkeypatch.setattr("solar_balancer.service.save_state", lambda state: None)
    b, ha = make_service(dlb_interval_seconds=2)
    start_forced(b, 14)

    async def no_statistics(message):
        raise HAError("sin estadísticas en la prueba")

    ha.ws_command = no_statistics

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.ensure_future(b.run(stop))
        await asyncio.sleep(0.3)
        assert b._dlb_running and b.dlb_out is not None and b.dlb_out.valid
        assert b.charger.desired_on and b.charger.desired_current == 14
        stop.set()
        await asyncio.wait_for(task, 5)
        assert not b._dlb_running

    run(scenario())


def test_dlb_can_read_the_house_from_a_dedicated_meter_entity():
    b, ha = make_service(dlb_home_entity="sensor.meter_home")
    ha.set("sensor.meter_home", 1.83, "kW", stamp=ha.stamp)
    ha.set("sensor.home_power", 0.1, "kW", stamp=ha.stamp)                  # el sensor derivado no se usa en el DLB
    run(b.dlb_tick())
    assert b.dlb_out.home_kw == 1.83 and b.dlb_out.cap == 8
