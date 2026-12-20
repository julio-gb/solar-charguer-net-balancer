# Changelog

## 0.10.3
- Atributos de `DLB estado` sin valores nulos: «pide_a» es 0 cuando no se pide carga y
  «parada_por_reinicio» es «no» o la hora a la que caduca la parada. El dashboard ya no muestra
  «Desconocido» en esas filas. El latido del DLB se muestra como «Conectado/Desconectado».

## 0.10.2
- Los atributos de `DLB estado` ya no incluyen valores en vivo (casa, total, tensión, motivo), que
  cambiaban en cada ciclo de 5 s y llenaban el historial de HA. Quedan los que cambian poco
  (periodo, límite, objetivo, intensidad que caben/pedida/aplicada). El motivo sigue en el registro
  de eventos y la traza del addon.

## 0.10.1
- Nueva opción `dlb_home_entity`: lectura de la potencia de la casa para el DLB. Los sensores
  derivados (agregados, min_max) solo se refrescan al cambiar el valor y el DLB los daba por
  caducados con la casa en reposo; con la lectura directa del medidor (se actualiza cada ~15 s) no
  ocurre. Si se deja vacía se usa la potencia del hogar de siempre.

## 0.10.0
- **DLB virtual** (límite dinámico de potencia). Casa + coche no superan la potencia contratada del
  periodo menos un margen (`dlb_margin_w`, 60 W). El techo de intensidad es
  `(contratada − margen − potencia de la casa) / tensión`: depende solo de la casa, así que no oscila
  aunque el cargador tarde en obedecer. Baja al instante, sube tras `dlb_up_hold_seconds` de margen
  sostenido, pausa la carga si no caben ni los amperios mínimos (tras `dlb_pause_delay_seconds`) y la
  reanuda tras `dlb_resume_hold_seconds`. Solo limita: la carga solar o forzada decide si se carga y
  cuánto se pide. Sin datos fiables de la casa pausa la carga. Si el coche consume más de lo
  ordenado, un lazo cerrado baja la orden. Se puede apagar con el interruptor «DLB activo» (modo
  solo registro).
- **Los límites salen de la tarifa**: `contracted_power_*` y `power_changes` son la única fuente. La
  intensidad máxima por periodo se deriva de ellos (`max_current_p1/p2` quedan obsoletos e ignorados).
  El periodo P1/P2 elige el lado conservador si el calendario y el sensor de laborables discrepan.
- Tensión real (`voltage_entity`): se usa para pasar kW a amperios, siempre hacia el lado seguro.
- **Regla de cesión**: si el propio cargador (su DLB físico) baja la intensidad después de haber
  aceptado la orden, el addon lo respeta y no reenvía su orden (antes se peleaban).
- **Parada por reinicio**: al parar el addon, o al pulsar «Pausar carga por reinicio» (HA lo hace al
  apagarse), la carga se detiene y se reanuda sola cuando Home Assistant lleva 90 s operativo.
- Nuevas entidades: `DLB estado`, `DLB intensidad máxima`, `DLB vigilancia` (latido que caduca a los
  60 s), `DLB activo`, `Potencia contratada vigente` y `Periodo de potencia` (conservan el último valor
  aunque el addon no esté), y los botones de parada/reanudación por reinicio.

## 0.9.6
- Intensidad máxima por periodo de potencia: `max_current_p1` (punta: laborables de 8 a 24 h) y
  `max_current_p2` (valle: 0-8 h, fines de semana y festivos). 0 usa `max_current`. Rigen en las
  decisiones solares y en la carga forzada, y bajan la intensidad al instante al entrar en un
  periodo más restrictivo (p. ej. a las 8:00).
- Potencia contratada con historial: la nueva opción `power_changes` (lista de
  `{since: AAAA-MM-DD, p1: kW, p2: kW}`) indica desde qué día rige cada potencia. Los días anteriores
  al primer cambio usan `contracted_power_p1_kw`/`p2_kw`. El término de potencia de los costes
  (mes, previsión, factura con Datadis) se calcula día a día, así que un cambio de potencia ya no
  reescribe el pasado del mes en curso.

## 0.9.5
- Objetivo de cobertura solar anual por defecto: 50 % (antes 60 %). Las instalaciones ya
  configuradas conservan su valor: se cambia en Ajustes → Objetivo.
- Dashboard: indicadores, línea de objetivo y textos al 50 %.

## 0.9.4
- MQTT: los valores decimales se redondean a la precisión con la que se muestran en HA antes de
  publicarse, y solo se publica cuando cambia ese valor redondeado. Las variaciones inapreciables
  (p. ej. 0,2491 → 0,2493 kW) ya no generan escrituras en el historial de HA.
- Al arrancar, los sensores sin dato se publican como `None` en lugar de `unknown`, que HA
  registraba como error en los sensores numéricos.

## 0.9.3
- Pico de potencia del cargador: además de descartar la lectura, se ignora 3 minutos el contador
  de energía del cargador, que también lo recogía (el 22/10 entraron 0,72 kWh por esa vía).
- Contadores de energía: si un contador cae a 0 y vuelve a su valor, se trata como un fallo de
  lectura y no como un reinicio (el 22/10 se sumaron de golpe 7,17 kWh de generación).
- Orden de mantenimiento `{"accion": "ajustar", "campo": "gen"|"home"|"ev", ...}` para corregir
  cualquier energía de una hora.

## 0.9.2
- «Factura con Datadis»: el detalle por día pasa al atributo `por_dia` (`dias` es el número de
  días facturados).

## 0.9.1
- «Factura con Datadis»: las horas anteriores al addon toman la generación de las estadísticas
  de HA del sensor de energía generada. Los días con generación 0 (corte del sensor) se marcan
  como sin dato de solar.

## 0.9.0
- Factura con el contador: nuevo sensor «Factura con Datadis» que calcula la factura del mes en
  curso y del anterior con el consumo horario de Datadis y la solar asignada que mide el addon.
  Las horas que Datadis aún no ha publicado se completan con el addon. Incluye desglose,
  energía por periodo, coste por día y la comparación con el addon en las mismas horas.
- Dashboard: sección «Factura con el contador» en Estadísticas con ventana de detalle.

## 0.8.2
- Se descartan las lecturas de potencia imposibles (más de 30 kW). El Beny reportó 409,6 kW
  unos segundos con el coche parado y se contabilizó como 1,1 kWh cargados.
- Orden de mantenimiento por MQTT (`solar_charger_balancer/maintenance/set`) para corregir
  la energía del coche de una hora concreta.

## 0.8.1
- «Histórico diario» incluye el coste de la energía comprada a la red del coche y del hogar
  (precio de cada hora con impuesto eléctrico e IVA).
- Dashboard: sección «Comprado a la red · 30 días» con coche frente a hogar en kWh y €.

## 0.8.0
- Cuadre con la distribuidora: nuevo sensor «Diferencia con Datadis» que compara, hora a hora,
  el consumo del contador (estadísticas de la integración e-data) con el que mide el addon,
  y el maxímetro mensual de punta y valle. Se actualiza cada 3 horas.
- Dashboard: pestaña «Datadis» y corrección de la línea del objetivo en la cobertura diaria.

## 0.7.0
- «Histórico diario» incluye, por día y para el mes en curso, la energía con sol y de la red
  del consumo total, del coche y del hogar.
- Nueva entidad «Vista estadísticas» (General / Coche / Hogar) para el selector del dashboard.
- Dashboard: sección «Consumo» que une «Últimos 30 días» y «Coche este mes», con selector
  de vista y escalas automáticas.

## 0.6.1
- Nuevo sensor «Previsión factura mes»: lo ya consumido más la media de los últimos 7 días
  completos para los días que quedan (y los del mes sin datos). Incluye el coste por día
  del mes para las gráficas.
- Dashboard: tabla Hoy / Ayer / Mes sin textos cortados, gráficas de coste diario y
  acumulado con previsión, y ventana con el desglose de la factura.

## 0.6.0
- Factura estimada con impuestos: sensores «Coste hoy», «Coste ayer» y «Coste mes» con
  desglose (potencia, energía, excedentes, bono social, alquiler, impuesto eléctrico, IVA).
- «Valor solar autoconsumida»: lo que habría costado la solar consumida, al precio de su hora.
- «Descuento excedentes»: rebaja de la factura por la energía vertida, impuestos incluidos.
- Nueva sección «Factura» en Ajustes y en el dashboard.
- Precios por defecto ajustados a la factura de Octopus 3 (0,1976 / 0,1186 / 0,0872 €/kWh).

## 0.5.2
- El motivo del modo explica por qué no se carga (coche desconectado, control desactivado,
  carga forzada) en lugar de «Esperando la primera decisión».

## 0.5.1
- Nuevo sensor «Histórico diario» con los últimos 30 días (carga solar/red del coche y
  cobertura) en un atributo: las gráficas de 30 días se ven al momento, sin esperar a
  las estadísticas a largo plazo de HA.

## 0.5.0
- Dashboard rediseñado: menos tarjetas, sin datos repetidos y gráficas más altas
  (energía por hora apilada, saldo de cada hora en kWh y vista de 30 días).
- Nuevos sensores con el resumen del día anterior (cobertura solar, carga del coche
  solar y de red) para las gráficas de 30 días.

## 0.4.3
- Si la potencia del cargador deja de leerse (microcorte, reinicio), la energía de ese
  tramo se toma del contador para no infravalorar lo cargado.

## 0.4.2
- Una carga iniciada en los últimos minutos de la hora se detiene al empezar la siguiente
  aunque no haya pasado el tiempo mínimo encendido, si el nuevo saldo no la cubre.

## 0.4.1
- La energía del cargador se calcula integrando su potencia en cada lectura (opción
  «Cálculo de la energía del cargador»: potencia / contador). Evita el error de los
  contadores que avanzan a saltos de 0,1 kWh.

## 0.4.0
- Nueva estrategia por defecto «acumulado»: solo carga con energía ya vertida en la hora,
  sin contar con el sol que queda. Evita importar por la tarde, cuando baja la producción
  o sube el consumo de la casa con datos de FusionSolar atrasados.
- La estrategia anterior queda como «prevision», con un factor de prudencia configurable.
- Opción «Los sensores del hogar incluyen el cargador»: el addon resta el consumo del cargador.
- Traza de diagnóstico de cada decisión y botón «Descargar diagnóstico» en la página.
- Más tiempo de espera (30 s) para las órdenes al cargador y mensajes de error más claros.

## 0.3.1
- Corrige el error 401 al arrancar: el proceso no recibía el token del Supervisor.

## 0.3.0
- Soporte para cargadores con botones de iniciar/parar (p. ej. Beny WiFi), botón para
  enviar la intensidad y sensor con la intensidad aplicada.
- Sensor de estado del cargador: detecta si está cargando o si el coche está desconectado
  (no se envían órdenes sin coche). Estados configurables.
- Si el coche no inicia la carga tras 3 intentos (p. ej. batería llena) deja de insistir
  hasta que cambie el estado del cargador.
- La configuración anterior con un interruptor se migra automáticamente.

## 0.2.0
- Página de configuración en el panel lateral de HA (Ingress): entidades en desplegables
  filtrados por unidad, editor de tramos de tarifa y festivos, y resto de parámetros.
- Los cambios se aplican en caliente, sin reiniciar el addon.
- Validación de tarifas: sin huecos ni solapes y cubriendo hasta las 24:00.
- El addon arranca aunque falten entidades y muestra «Sin configurar».

## 0.1.1
- Icono y logo del addon.

## 0.1.0
- Primera versión: control de carga por balance neto horario, carga forzada puntual,
  tolerancia a microcortes del cargador, cobertura solar anual, SoC estimado, ahorro
  y entidades en HA por MQTT Discovery.
