# Solar Charger Balancer

Carga el coche con los excedentes de las placas usando el **balance neto horario**:
lo que cuenta es que cada hora de reloj (hh:00–hh:59) cierre sin importar energía neta
de la red, aunque dentro de la hora haya momentos de importación.

## Requisitos
- Broker MQTT (complemento Mosquitto) e integración MQTT activa.
- Entidades del inversor (potencia y energía acumulada de placas y hogar).
- Integración del cargador con interruptor (`switch`) e intensidad (`number`).
- Para el dashboard: Mushroom y ApexCharts Card (HACS).

## Configuración
Abre **Solar Charger** en la barra lateral de HA. Cada entidad se elige en un desplegable
que solo muestra las compatibles (potencias en W/kW, energías en Wh/kWh, interruptores,
intensidades en A, batería en %). Marca «Mostrar todas» si la tuya no aparece.
Ahí también se editan tarifas, festivos y el resto de parámetros; al guardar se aplican
sin reiniciar. La pestaña «Configuración» del addon solo aporta los valores iniciales:
lo guardado en la página tiene prioridad.

## Cargador Beny WiFi (ejemplo)
| Campo | Entidad |
|---|---|
| Iniciar carga | `button.<serie>_start_charging` |
| Parar carga | `button.<serie>_stop_charging` |
| Estado del cargador | `sensor.<serie>_charger_state` |
| Estados «cargando» | `charging` |
| Estados «coche desconectado» | `unplugged` |
| Intensidad a enviar | `number.<serie>_max_current_control` |
| Botón para enviar la intensidad | `button.<serie>_send_max_current` |
| Intensidad actual | `sensor.<serie>_max_current` |

Si paras la carga desde la app Z-Box con el control automático activado, el addon la
volverá a iniciar si hay excedente. Desactiva «Control automático» para mandar tú.

## Cómo decide (cada 5 min por defecto)
**Estrategia «acumulado» (recomendada):** solo carga con la energía ya vertida en la hora en
curso, más una parte prudente del excedente actual (factor 0,5 por defecto) durante el
siguiente ciclo. Al empezar cada hora espera a acumular saldo; nunca carga a cuenta de sol
futuro, así que tolera datos atrasados y tardes con producción decreciente.

**Estrategia «prevision»:** cuenta también con el excedente actual hasta el final de la hora.
Carga antes, pero puede importar si el sol baja o la casa consume más de lo previsto.

En ambas:
- La intensidad se ajusta entre la mínima y la máxima para que la hora cierre con saldo ≥ 0.
- En los últimos minutos (10 por defecto) solo arranca si el saldo ya acumulado cubre la carga.
- Se respetan tiempos mínimos de encendido/apagado.

Las lecturas que llegan tarde tras el cambio de hora se reparten entre la hora anterior y
la nueva según su marca de tiempo (la hora anterior se cierra 10 min después).

## DLB virtual (límite dinámico de potencia)
El DLB reparte la potencia contratada entre la casa y el coche. Cada `dlb_interval_seconds` (5 s) lee
la potencia de la casa y calcula cuántos amperios caben: `(contratada − margen − casa) / tensión`,
con la potencia contratada del periodo vigente (P1 laborables de 8 a 24 h, P2 el resto) de la sección
Factura. Es el techo de lo que pida la carga solar o forzada: nunca arranca ni sube por encima.

- **Baja** al instante; **sube** solo si el margen se mantiene `dlb_up_hold_seconds`.
- **Pausa** si no caben ni los amperios mínimos durante `dlb_pause_delay_seconds`, y **reanuda**
  tras `dlb_resume_hold_seconds` de margen sostenido.
- **Sin datos** de la casa (o con más de `dlb_data_max_age_seconds` de antigüedad) pausa la carga.
- **Lazo cerrado**: si el coche consume más de lo ordenado y el total supera el objetivo, baja la orden.
- **Tensión**: `voltage_entity` da la tensión real. Para calcular lo que cabe se usa la mayor
  (mínimo la tensión fija); para recortar, la menor.
- **Cargador con DLB propio**: si el cargador baja su intensidad tras aceptar la orden, el addon lo
  respeta y no la reenvía. Conviene fijar el límite del DLB del cargador algo por encima de la
  potencia contratada más alta.
- El interruptor «DLB activo» lo apaga (modo solo registro: calcula y publica, pero no limita).
- **Latido**: `DLB vigilancia` se publica en cada ciclo y caduca a los 60 s si el addon se detiene.
  Un vigilante en Home Assistant puede parar la carga si el latido falta.
- **Reinicios**: al parar el addon se detiene la carga y se retoma sola. Para reiniciar HA, la
  automatización de ejemplo pulsa «Pausar carga por reinicio» al apagarse HA; la parada se libera
  cuando HA lleva 90 s operativo (y caduca sola a los 20 min).
- Limitación: con el control automático desactivado el DLB no actúa sobre el cargador.

## Carga forzada
Desde las entidades del addon: indica el **inicio** (`AAAA-MM-DD HH:MM` o `HH:MM`), la
**duración** y la **intensidad**, y pulsa **Programar carga forzada**. Es puntual: ignora las
reglas solares, termina a la hora fijada aunque haya cortes y después vuelve al modo solar.
**Cancelar carga forzada** la anula.

## Microcortes del cargador
- Cortes más cortos que la tolerancia: no generan aviso.
- Al reconectar, el addon lee el estado real y reenvía el estado deseado (con reintentos espaciados).
- Si el corte supera el tiempo de aviso, crea una notificación en HA.

## Control automático
El interruptor **Control automático** permite desactivar el addon sin pararlo; mientras
está apagado no envía órdenes al cargador (la carga forzada programada sí se ejecuta).
Si cambias la carga desde la app Z-Box con el control activado, el addon volverá a
aplicar su propio estado en el siguiente ciclo.

## Factura estimada
Sensores con impuestos incluidos, calculados con el balance neto de cada hora:
- **Coste hoy / ayer / mes**: potencia + energía importada − compensación de excedentes,
  impuesto eléctrico, bono social, alquiler de equipos e IVA (mismo orden que la factura de
  Octopus). Los atributos llevan el desglose. El mes es natural y los términos fijos cuentan
  desde el primer día con datos del addon (atributo `desde`).
- **Valor solar autoconsumida**: lo que habría costado la solar consumida al precio de su
  hora, con impuesto eléctrico e IVA (atributos hoy, ayer, mes, año).
- **Descuento excedentes**: cuánto rebajan los excedentes el total de la factura, impuestos
  incluidos. Si superan el coste de la energía, el sobrante se descuenta del total
  (Solar Wallet). El atributo `linea_factura_mes` es el importe sin impuestos que aparece
  en la línea «Excedente de energía».
- **Previsión factura mes**: lo ya consumido en días cerrados más la media de los últimos
  7 días completos para hoy, los días que quedan y los días del mes sin datos.

Los importes fijos (potencia, bono social, alquiler, impuestos) se configuran en la sección
**Factura** de Ajustes. Es una estimación: la factura real usa las lecturas del contador.

## Cuadre con Datadis
Si tienes la integración **e-data** (Datadis), el addon lee cada 3 horas sus estadísticas de
consumo horario y maxímetro y publica **Diferencia con Datadis**: (addon − contador) ÷ contador
en los últimos 30 días, solo con las horas que tienen ambos datos y días con ≥ 22 horas del addon.
El atributo `dias` trae el detalle diario y `maximetro` la potencia máxima de cada mes.
e-data no recibe el autoconsumo ni los excedentes de una instalación compartida: se cuadra el
consumo bruto (hogar + coche).

## Diagnóstico
En la página de configuración, **Descargar diagnóstico** genera un JSON con la configuración,
las horas cerradas de los últimos 14 días, los eventos y la traza de cada decisión (lecturas,
saldo, motivo, orden enviada y estado del cargador).

## Datos que guarda
`/data/state.json`: histórico horario (≈ 400 días), configuración de la carga forzada,
último SoC real y registro de eventos. Sobrevive a reinicios.

## Limitaciones conocidas (v0.1)
- La previsión dentro de la hora supone que la potencia solar y del hogar se mantienen.
- Comprobar en real que el ë-C4 reanuda la carga tras pausas largas.
- El ahorro se calcula sin impuestos: energía solar cargada × (precio del tramo − compensación).
