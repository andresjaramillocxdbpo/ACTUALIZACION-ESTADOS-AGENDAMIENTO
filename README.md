# Actualización de estados de agendamiento (ventas hogar)

App Flask que consulta en moduloagenda las OTs de las ventas de hogar del CRM y actualiza el estado de
cada venta (`ventas_hogar.fk_estado_venta`) según las reglas de `estados_hohar.json`. Es hermana de
`aut_agendamiento` y reutiliza su motor de consulta (login con PIN por correo, hilos, reintentos).

## Tablas (base `aut_agendam`)

Tablas propias, prefijo `crm_` (se crean solas al arrancar):

| Tabla | Contenido |
|---|---|
| `crm_usuarios` | Cuentas de moduloagenda (usuario, clave cifrada, sesión de correo, activo). Pantalla **Usuarios**. |
| `crm_sesiones_correo` | De dónde se lee el PIN (Outlook por código o IMAP). Pantalla **Correos**. |
| `crm_programacion` | Cada cuánto, horario y días, modo (simulación/aplicar), hilos, usuario del CRM que firma, retención. |
| `crm_consultas` | Qué ventas toma cada ciclo: ventana por fecha de venta o de agenda, **estados a incluir y a excluir**, condición SQL opcional. Pantalla **Consultas**. |
| `crm_reglas` | JSON de reglas (al inicio, copia de `estados_hohar.json`; se edita en la pantalla Reglas). |
| `crm_ciclos`, `crm_ejecuciones` | Cada ciclo y cada usuario que participó. |
| `crm_resultados` | **Log**: una fila por venta y ciclo con la decisión, la regla, el motivo y si se aplicó. |
| `crm_cortes` | Un **corte por día**: cuándo y quién lo cargó, ventas por consulta, cierre y envío en el reporte. Pantalla **Cortes**. |
| `crm_ventas_dia` | Las ventas del corte: datos de la venta (OT, cuenta, negocio, fechas), consulta, **estado inicial**, seguimiento de cada ciclo, **historial de actualizaciones** (JSON) y **estado final del día**. Pantalla **Ventas del día**. |
| `crm_notificaciones` | Configuración del reporte de la mañana (cuenta que envía, destinatarios, hora, contenido) y de la alerta de cuentas. Pantalla **Reporte**. |
| `crm_alertas` | Casos de la alerta de cuentas por revisar (visita COMPLETADO con otra cuenta) y cuándo se avisaron. |
| `crm_auditoria` | Acciones de los usuarios en la web. |

## El día: corte, ciclos y cierre

1. **Inicio del día** (hora de corte en Programación, 06:30 por defecto, días marcados): se cierra el día
   anterior y se carga el **corte** de hoy. Las **consultas activas** corren **una sola vez**, por orden.
   Una venta que sale en varias queda con la primera; nunca se toman los estados excluidos de las Reglas.
   Cada venta queda en `crm_ventas_dia` con sus datos y el **estado con el que empieza el día**.
2. **Ciclos** (cada *N* minutos dentro del horario, con los usuarios marcados): no vuelven a correr las
   consultas. Releen del CRM solo las ventas del corte, saltan las que ya quedaron en un estado excluido
   (p. ej. ya INSTALADO) y reconsultan el resto en moduloagenda. Las ventas que entran al CRM durante el
   día se toman **en el corte de mañana**. Si al primer ciclo aún no hay corte, el ciclo lo carga.
3. Cada consulta actualiza el seguimiento de la venta (estado actual, propuesto, agenda, regla) y agrega
   una entrada a `actualizaciones` **solo si algo cambió** respecto a la anterior.
4. **Cierre**: pasada la medianoche se lee del CRM el estado de las ventas del corte y queda como
   **estado final** (incluye cambios a mano o de otros procesos).

En **Cortes** (admin) se puede cargar el corte de hoy a mano, agregarle las ventas nuevas o reemplazarlo
(si se cambiaron las consultas), y **eliminar cortes pasados**: las ventas cargadas y, opcionalmente, los
ciclos y resultados de esos días. Automático: "Guardar registro (días)" en Programación (1 = solo se
conserva el día anterior, que es el del reporte).

## Reporte de la mañana

Un **solo correo al día** (no uno por ejecución), a la hora y días configurados, con lo que hizo el bot el
día anterior: ventas tomadas, cuántas cambiaron, cuántas cambió la app, propuestas sin aplicar, resumen
por consulta, tabla estado inicial → final, detalle de cambios y Excel adjunto (cada parte se activa o no).
Si un día no se envía, el siguiente envío reporta el último día con actividad aún no reportado.

La cuenta que envía puede ser cualquiera de las dos clases de **Correos**:
- **Outlook**: Microsoft Graph (queda en Elementos enviados).
- **mail**: SMTP del mismo servidor y credenciales que su IMAP (puerto/seguridad configurables, 465 SSL por defecto).

O un servidor SMTP manual. Hay vista previa, envío de prueba a un solo correo y envío manual de cualquier día.

### Alerta de cuentas por revisar

Correo **aparte** del reporte, con sus propios destinatarios (pantalla Reporte, misma cuenta que envía).
Al terminar cada ciclo se guardan en `crm_alertas` las visitas COMPLETADO con la cuenta distinta o en cero
y los casos nuevos se envían en un solo correo. Cada caso se avisa **una vez** (otra vez solo si cambian
las cuentas). Si el envío falla, quedan pendientes y se reintentan al terminar el siguiente ciclo.

Usuarios y correos funcionan exactamente igual que en aut_agendamiento (crear, editar, probar login,
iniciar sesión de Outlook, ver último PIN), pero son independientes de los de esa app.

Única tabla compartida: `app_usuarios` (login web: mismos usuarios, claves y roles que aut_agendamiento;
se administran allá).

## Reglas (orden de evaluación)

1. Estado del CRM en **estados a excluir** → no se consulta ni se toca.
2. OT sin datos en moduloagenda tras todos los intentos → **NO ENCONTRADO AGENDAMIENTO**.
3. Cuenta en agendamiento en **cero** o **distinta** a la del CRM → **OT CANCELADA**. Excepción: si
   agendamiento dice **COMPLETADO** (lista `revisar_cuenta` de las Reglas), la visita se hizo y lo probable
   es que la cuenta esté mal digitada: la venta se **omite** (regla "Revisar cuenta") y se avisa por la
   alerta de correo.
4. Misma cuenta y agendamiento **CANCELADA** → **NO INSTALADO**.
5. Si no, el **conversor de estados** (p. ej. COMPLETADO → INSTALADO).
6. Venta **RECHAZADO**: solo puede pasar a **INSTALADO**; cualquier otro resultado se omite.
7. Mismo estado que ya tiene → sin cambio.

Las cuentas se comparan solo por dígitos y sin ceros a la izquierda. Los ids de estado se resuelven por
nombre en el segmento `RESIDENCIAL` de la tabla `estados` (los nombres se repiten entre segmentos).

## Qué escribe en el CRM (solo en modo Aplicar)

Igual que cuando un usuario edita la venta en el CRM, y **solo si algo cambia** (si no, no se
actualiza ni se registra nada):

- `ventas_hogar`: `fk_estado_venta`, los datos de agendamiento que cambien (`estado_agenda`,
  `franja_agenda`, `resultado_de_la_visita`, `notas_agendamiento` + `fecha_actualizacion_agendamiento`) y
  `fecha_actualizacion`. Un dato de agendamiento vacío no borra el que ya tiene la venta.
  Cuando la venta queda **INSTALADO**, `fecha_agenda` toma la **Fecha Programada** de agendamiento
  (como fecha; si no se reconoce, no se toca).
- `ventas_hogar_historial`: una fila cuando cambia el estado.
- `log_cambios_ventas`: `accion = 'Actualización automática agendamiento'`, con `informacion_anterior` / `informacion_nueva`
  en JSON solo con los campos que cambiaron más `fecha_actualizacion` (ISO UTC, como el CRM), y
  `ventas_hogar = id`. Ejemplo:
  `{"estado_venta":"AGENDADO","estado_agenda":null,"fecha_actualizacion":"2026-07-01T14:08:27.000Z"}` →
  `{"estado_venta":"INSTALADO","estado_agenda":"COMPLETADO","fecha_actualizacion":"2026-12-02T20:37:17.921Z"}`.
- Firma: el usuario del CRM de Programación; **7448 (Agenda.auto, AGENDAMIENTO AUTOMATIZACION)**.

Cada UPDATE exige que la venta siga en el estado leído: si alguien la cambió a mano durante el ciclo,
no se pisa y queda en el log como no aplicada. En modo **Simulación** (el inicial) no se escribe nada en
el CRM; solo queda el log en `crm_resultados`.

## Instalación

```bash
python -m venv venv
venv\Scripts\pip install -r requirements.txt
```

En `instance/` (no va al repositorio):

- `config.json`: mismas conexiones que aut_agendamiento (`base_agendam` y `crm`). Para probar escrituras
  se puede apuntar `crm.database` a `CRMPiloto`.
- `secret.key`: cifra las claves de `crm_usuarios` y los cachés de `crm_sesiones_correo`. Se genera sola
  al primer arranque; **si se pierde hay que volver a cargar claves y sesiones**. Al migrar de equipo,
  copiar la carpeta `instance/` completa.

```bash
venv\Scripts\python serve.py     # 0.0.0.0:8051 (aut_agendamiento usa 8050)
```

Un solo proceso (el programador y el estado del ciclo viven en memoria). Salud: `GET /salud`.
Logs: `instance/logs/app.log`.

## Puesta en marcha

1. **Correos**: crear la sesión de correo e iniciar sesión (Outlook) o poner los datos IMAP; probar "Ver último PIN".
2. **Usuarios**: crear las cuentas de moduloagenda, asignarles la sesión de correo y "Probar login".
   Mejor que no sean cuentas que aut_agendamiento use a la misma hora (posible cierre de sesión mutuo).
3. **Reglas**: revisar el JSON y que todos los estados destino tengan id.
4. **Consultas**: ajustar la consulta inicial (últimos 60 días por fecha de venta) o crear otras; "Probar" muestra cuántas ventas toma.
5. **Programación**: ejecutar ahora en **Simulación** y revisar **Ventas del día** y **Resultados** (exportan CSV).
6. **Reporte**: elegir la cuenta que envía, destinatarios y hora; usar "Enviar prueba".
7. Configurar el id del usuario del CRM, pasar a **Aplicar** y activar la ejecución automática.

## Pruebas

```bash
venv\Scripts\python -m pytest -q tests
```
