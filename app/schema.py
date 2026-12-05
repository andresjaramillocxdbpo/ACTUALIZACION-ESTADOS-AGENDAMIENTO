"""Tablas propias de esta app en aut_agendam (prefijo crm_, idempotente).

Las cuentas de moduloagenda (crm_usuarios) y las sesiones de correo para el PIN
(crm_sesiones_correo) son PROPIAS: misma estructura y misma gestión que en
aut_agendamiento, pero independientes.

Única tabla compartida con aut_agendamiento: app_usuarios (login web), que aquí
solo se lee. Si falta, la app no arranca.
"""

import json

from . import db
from .services import reglas

COMPARTIDAS = ("app_usuarios",)

TABLAS = [
    """
    CREATE TABLE IF NOT EXISTS crm_sesiones_correo (
      id            INT AUTO_INCREMENT PRIMARY KEY,
      nombre        VARCHAR(60)  NOT NULL UNIQUE,
      tipo          VARCHAR(10)  NOT NULL DEFAULT 'outlook' COMMENT 'outlook (Graph) o mail (IMAP)',
      correo        VARCHAR(150) NULL COMMENT 'outlook: cuenta logueada; mail: usuario IMAP',
      carpeta       VARCHAR(120) NOT NULL DEFAULT 'TOKENS_AGENDAMIENTO',
      remitente     VARCHAR(150) NOT NULL DEFAULT 'no-reply@gpin.com.co',
      cache         LONGTEXT     NULL COMMENT 'outlook: caché MSAL cifrado',
      imap_host     VARCHAR(150) NULL,
      imap_puerto   INT          NULL DEFAULT 993,
      imap_clave    VARCHAR(500) NULL COMMENT 'cifrada',
      ultimo_login  DATETIME     NULL,
      created_at    DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crm_usuarios (
      id                INT AUTO_INCREMENT PRIMARY KEY,
      usuario           VARCHAR(60)  NOT NULL UNIQUE,
      clave             VARCHAR(500) NOT NULL COMMENT 'cifrada',
      sesion_correo_id  INT          NULL,
      isactive          TINYINT      NOT NULL DEFAULT 0,
      ultimo_login_ok   DATETIME     NULL,
      ultimo_error      VARCHAR(500) NULL,
      created_at        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
      CONSTRAINT fk_crm_usuarios_sesion FOREIGN KEY (sesion_correo_id)
        REFERENCES crm_sesiones_correo(id) ON DELETE SET NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crm_programacion (
      id                     INT          PRIMARY KEY,
      activo                 TINYINT      NOT NULL DEFAULT 0,
      modo                   VARCHAR(12)  NOT NULL DEFAULT 'simulacion' COMMENT 'simulacion o aplicar',
      intervalo_min          INT          NOT NULL DEFAULT 120,
      hora_inicio            TIME         NOT NULL DEFAULT '07:00:00',
      hora_fin               TIME         NOT NULL DEFAULT '19:00:00',
      hora_corte             TIME         NOT NULL DEFAULT '06:30:00' COMMENT 'inicio del día: se cierra el anterior y se carga el corte',
      dias                   VARCHAR(20)  NOT NULL DEFAULT '0,1,2,3,4,5',
      hilos_por_usuario      INT          NOT NULL DEFAULT 6,
      max_sin_respuesta_min  INT          NOT NULL DEFAULT 15,
      max_intentos_ot        INT          NOT NULL DEFAULT 5,
      crm_usuario_id         INT          NULL DEFAULT 1 COMMENT 'usuarios.id del CRM que firma historial y log de cambios (1 = DIME AUTOMATIZACIÓN)',
      retencion_dias         INT          NOT NULL DEFAULT 90,
      ultima_limpieza        DATE         NULL,
      ultimo_ciclo           DATETIME     NULL,
      servicio_estado        VARCHAR(20)  NULL,
      servicio_desde         DATETIME     NULL,
      servicio_detalle       VARCHAR(500) NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crm_reglas (
      id              INT          PRIMARY KEY,
      contenido       TEXT         NOT NULL COMMENT 'JSON con el formato de estados_hohar.json',
      actualizado_at  DATETIME     NULL,
      actualizado_por VARCHAR(60)  NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crm_ciclos (
      id           INT AUTO_INCREMENT PRIMARY KEY,
      origen       VARCHAR(12)  NOT NULL COMMENT 'programado, manual',
      modo         VARCHAR(12)  NOT NULL,
      iniciado_por VARCHAR(60)  NULL,
      inicio       DATETIME     NOT NULL,
      fin          DATETIME     NULL,
      estado       VARCHAR(12)  NOT NULL COMMENT 'corriendo, ok, error, cancelado, sin_servicio',
      ventas       INT          NOT NULL DEFAULT 0,
      ots          INT          NOT NULL DEFAULT 0,
      consultadas  INT          NOT NULL DEFAULT 0,
      cambios      INT          NOT NULL DEFAULT 0 COMMENT 'cambios de estado (aplicados o simulados)',
      sin_cambio   INT          NOT NULL DEFAULT 0,
      omitidas     INT          NOT NULL DEFAULT 0,
      errores      INT          NOT NULL DEFAULT 0,
      mensaje      VARCHAR(500) NULL,
      KEY ix_crm_ciclos_inicio (inicio)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crm_ejecuciones (
      id          INT AUTO_INCREMENT PRIMARY KEY,
      ciclo_id    INT          NOT NULL,
      usuario_id  INT          NULL,
      usuario     VARCHAR(60)  NULL,
      inicio      DATETIME     NOT NULL,
      fin         DATETIME     NULL,
      estado      VARCHAR(12)  NOT NULL,
      ok          INT          NOT NULL DEFAULT 0,
      errores     INT          NOT NULL DEFAULT 0,
      mensaje     VARCHAR(500) NULL,
      KEY ix_crm_ejec_ciclo (ciclo_id),
      CONSTRAINT fk_crm_ejec_ciclo FOREIGN KEY (ciclo_id) REFERENCES crm_ciclos(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crm_resultados (
      id               BIGINT AUTO_INCREMENT PRIMARY KEY,
      ciclo_id         INT          NOT NULL,
      venta_id         INT          NOT NULL COMMENT 'ventas_hogar.id',
      ot               VARCHAR(30)  NOT NULL,
      cuenta_crm       VARCHAR(30)  NULL,
      cuenta_agenda    VARCHAR(30)  NULL,
      estado_crm       VARCHAR(60)  NULL COMMENT 'estado de la venta antes',
      estado_agenda    VARCHAR(80)  NULL COMMENT 'estado en moduloagenda',
      resultado_visita VARCHAR(200) NULL,
      fecha_programada VARCHAR(30)  NULL,
      franja           VARCHAR(30)  NULL,
      tecnico          VARCHAR(150) NULL,
      accion           VARCHAR(12)  NOT NULL COMMENT 'cambiar, sin_cambio, omitir, error',
      estado_nuevo     VARCHAR(60)  NULL,
      regla            VARCHAR(30)  NULL,
      motivo           VARCHAR(300) NULL,
      aplicado         TINYINT      NOT NULL DEFAULT 0 COMMENT '1 = se escribió en el CRM',
      error            VARCHAR(500) NULL,
      creado_at        DATETIME     NOT NULL,
      KEY ix_crm_res_ciclo (ciclo_id, accion),
      KEY ix_crm_res_venta (venta_id, creado_at),
      KEY ix_crm_res_ot (ot, creado_at),
      KEY ix_crm_res_fecha (creado_at, accion),
      CONSTRAINT fk_crm_res_ciclo FOREIGN KEY (ciclo_id) REFERENCES crm_ciclos(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crm_auditoria (
      id        BIGINT AUTO_INCREMENT PRIMARY KEY,
      fecha     DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP,
      usuario   VARCHAR(60)  NULL,
      ip        VARCHAR(45)  NULL,
      accion    VARCHAR(80)  NOT NULL,
      detalle   VARCHAR(500) NULL,
      resultado SMALLINT     NULL,
      KEY ix_crm_auditoria_fecha (fecha)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crm_consultas (
      id                INT AUTO_INCREMENT PRIMARY KEY,
      nombre            VARCHAR(100) NOT NULL,
      activo            TINYINT      NOT NULL DEFAULT 1,
      orden             INT          NOT NULL DEFAULT 0 COMMENT 'si una venta sale en varias, queda con la de menor orden',
      campo_fecha       VARCHAR(20)  NOT NULL DEFAULT 'fecha_venta' COMMENT 'fecha_venta o fecha_agenda',
      dias              INT          NOT NULL DEFAULT 60 COMMENT 'ventas con campo_fecha en los últimos N días',
      estados_incluir   VARCHAR(500) NULL COMMENT 'solo ventas en estos estados del CRM (vacío = todos)',
      estados_excluir   VARCHAR(500) NULL COMMENT 'nunca ventas en estos estados del CRM',
      condicion_extra   TEXT         NULL COMMENT 'condición SQL adicional (alias vh, e, n)',
      ultima_ejecucion  DATETIME     NULL,
      ultimo_total      INT          NULL,
      ultimo_error      VARCHAR(500) NULL,
      created_at        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crm_cortes (
      fecha              DATE         PRIMARY KEY COMMENT 'día del corte: las ventas se toman del CRM una vez al día',
      cargado_at         DATETIME     NOT NULL,
      cargado_por        VARCHAR(60)  NULL COMMENT 'programador, ciclo o el usuario web',
      total              INT          NOT NULL DEFAULT 0,
      detalle            TEXT         NULL COMMENT 'JSON: ventas por consulta y errores de la carga',
      cerrado_at         DATETIME     NULL COMMENT 'cuando se leyó del CRM el estado final',
      reportado_at       DATETIME     NULL COMMENT 'cuando salió en el reporte de la mañana'
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crm_ventas_dia (
      fecha              DATE         NOT NULL COMMENT 'crm_cortes.fecha',
      venta_id           INT          NOT NULL COMMENT 'ventas_hogar.id',
      ot                 VARCHAR(30)  NOT NULL,
      cuenta_crm         VARCHAR(30)  NULL,
      negocio            VARCHAR(100) NULL,
      fecha_venta        DATETIME     NULL,
      fecha_agenda       DATE         NULL,
      consulta_id        INT          NULL,
      consulta_nombre    VARCHAR(100) NULL COMMENT 'copia del nombre (por si la consulta se borra)',
      estado_inicial     VARCHAR(60)  NULL COMMENT 'estado en el CRM al cargar el corte (inicio del día)',
      estado_inicial_id  INT          NULL,
      agenda_inicial     VARCHAR(80)  NULL COMMENT 'ventas_hogar.estado_agenda al cargar el corte',
      cargado_at         DATETIME     NOT NULL,
      consultas_hechas   INT          NOT NULL DEFAULT 0 COMMENT 'veces que se consultó en moduloagenda en el día',
      primer_ciclo_id    INT          NULL,
      primer_visto       DATETIME     NULL COMMENT 'primera consulta en moduloagenda',
      estado_actual      VARCHAR(60)  NULL COMMENT 'estado en el CRM tras el último ciclo del día',
      estado_propuesto   VARCHAR(60)  NULL COMMENT 'estado que indicaron las reglas en el último ciclo',
      estado_agenda      VARCHAR(80)  NULL COMMENT 'último estado visto en moduloagenda',
      ultima_accion      VARCHAR(12)  NULL,
      ultima_regla       VARCHAR(30)  NULL,
      ultimo_motivo      VARCHAR(300) NULL,
      cambios_aplicados  INT          NOT NULL DEFAULT 0 COMMENT 'cambios de estado escritos por esta app en el día',
      ultimo_ciclo_id    INT          NULL,
      ultimo_visto       DATETIME     NULL,
      actualizaciones    LONGTEXT     NULL COMMENT 'JSON: una entrada cada vez que cambia lo visto o decidido',
      ultima_firma       VARCHAR(250) NULL COMMENT 'resumen de la última entrada (para no repetirla)',
      estado_final       VARCHAR(60)  NULL COMMENT 'estado en el CRM al cerrar el día (después de medianoche)',
      cerrado_at         DATETIME     NULL,
      PRIMARY KEY (fecha, venta_id),
      KEY ix_crm_vdia_consulta (fecha, consulta_id),
      KEY ix_crm_vdia_ot (ot, fecha)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crm_notificaciones (
      id                     INT          PRIMARY KEY,
      metodo                 VARCHAR(10)  NOT NULL DEFAULT 'outlook' COMMENT 'outlook (Graph) o smtp',
      sesion_correo_id       INT          NULL COMMENT 'crm_sesiones_correo tipo outlook que envía',
      smtp_host              VARCHAR(150) NULL,
      smtp_puerto            INT          NOT NULL DEFAULT 465,
      smtp_seguridad         VARCHAR(10)  NOT NULL DEFAULT 'ssl' COMMENT 'ssl, starttls, ninguna',
      smtp_usuario           VARCHAR(150) NULL,
      smtp_clave             VARCHAR(500) NULL COMMENT 'cifrada',
      remitente              VARCHAR(150) NULL,
      reporte_activo         TINYINT      NOT NULL DEFAULT 0,
      reporte_hora           TIME         NOT NULL DEFAULT '07:00:00',
      reporte_dias           VARCHAR(20)  NOT NULL DEFAULT '0,1,2,3,4,5' COMMENT 'días en que se envía (0=lunes)',
      reporte_para           TEXT         NULL,
      reporte_cc             TEXT         NULL,
      reporte_cco            TEXT         NULL,
      reporte_asunto         VARCHAR(255) NULL COMMENT 'vacío = automático; admite {variables}',
      reporte_adjuntar       TINYINT      NOT NULL DEFAULT 1 COMMENT 'adjuntar Excel con el detalle',
      reporte_por_consulta   TINYINT      NOT NULL DEFAULT 1,
      reporte_transiciones   TINYINT      NOT NULL DEFAULT 1 COMMENT 'tabla estado inicial -> estado final',
      reporte_detalle_cambios TINYINT     NOT NULL DEFAULT 0 COMMENT 'listar en el cuerpo las ventas que cambiaron',
      reporte_ultimo         DATE         NULL COMMENT 'día en que se envió por última vez',
      reporte_ultimo_dia     DATE         NULL COMMENT 'último día reportado',
      ultimo_envio           DATETIME     NULL,
      ultimo_error           VARCHAR(500) NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
    """,
    """
    CREATE TABLE IF NOT EXISTS crm_alertas (
      id               BIGINT AUTO_INCREMENT PRIMARY KEY,
      tipo             VARCHAR(30)  NOT NULL COMMENT 'revisar_cuenta',
      venta_id         INT          NOT NULL,
      ot               VARCHAR(30)  NOT NULL,
      cuenta_crm       VARCHAR(30)  NOT NULL DEFAULT '',
      cuenta_agenda    VARCHAR(30)  NOT NULL DEFAULT '',
      estado_crm       VARCHAR(60)  NULL,
      estado_agenda    VARCHAR(80)  NULL,
      fecha_programada VARCHAR(30)  NULL,
      tecnico          VARCHAR(150) NULL,
      negocio          VARCHAR(100) NULL,
      ciclo_id         INT          NULL COMMENT 'ciclo que la detectó',
      detectada_at     DATETIME     NOT NULL,
      alertado_at      DATETIME     NULL COMMENT 'cuándo se envió el correo (NULL = pendiente)',
      UNIQUE KEY ux_crm_alerta (tipo, venta_id, cuenta_crm, cuenta_agenda),
      KEY ix_crm_alerta_pend (tipo, alertado_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT 'cada caso se avisa una vez (otra vez si cambian las cuentas)'
    """,
]

# ALTER TABLE ... ADD COLUMN IF NOT EXISTS para bases creadas con versiones anteriores
COLUMNAS_NUEVAS: list[str] = [
    "ALTER TABLE crm_programacion ADD COLUMN IF NOT EXISTS hora_corte TIME NOT NULL DEFAULT '06:30:00' "
    "COMMENT 'inicio del día: se cierra el anterior y se carga el corte' AFTER hora_fin",
    # Alerta de cuentas por revisar (correo aparte del reporte de la mañana, misma cuenta que envía)
    "ALTER TABLE crm_notificaciones ADD COLUMN IF NOT EXISTS alerta_cuenta_activo TINYINT NOT NULL DEFAULT 0 "
    "COMMENT 'enviar la alerta de visitas COMPLETADO con la cuenta distinta'",
    "ALTER TABLE crm_notificaciones ADD COLUMN IF NOT EXISTS alerta_cuenta_para TEXT NULL",
    "ALTER TABLE crm_notificaciones ADD COLUMN IF NOT EXISTS alerta_cuenta_cc TEXT NULL",
    "ALTER TABLE crm_notificaciones ADD COLUMN IF NOT EXISTS alerta_ultimo_envio DATETIME NULL",
    "ALTER TABLE crm_notificaciones ADD COLUMN IF NOT EXISTS alerta_ultimo_error VARCHAR(500) NULL",
]

CONSULTA_INICIAL = ("Ventas hogar últimos 60 días", "fecha_venta", 60)


def crear_tablas():
    faltan = [t for t in COMPARTIDAS
              if not db.one("SELECT 1 x FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
                            "AND TABLE_NAME=%s", (t,))]
    if faltan:
        raise RuntimeError(f"Faltan tablas compartidas de aut_agendamiento en la base: {', '.join(faltan)}")
    with db.cursor() as cur:
        for sql in TABLAS + COLUMNAS_NUEVAS:
            cur.execute(sql)
        cur.execute("INSERT IGNORE INTO crm_programacion (id) VALUES (1)")
        cur.execute("UPDATE crm_programacion SET crm_usuario_id=1 WHERE id=1 AND crm_usuario_id IS NULL")
        cur.execute("INSERT IGNORE INTO crm_notificaciones (id) VALUES (1)")
        cur.execute("SELECT EXISTS(SELECT 1 FROM crm_consultas) hay")
        if not cur.fetchone()["hay"]:
            cur.execute("INSERT INTO crm_consultas (nombre, campo_fecha, dias) VALUES (%s,%s,%s)", CONSULTA_INICIAL)
        cur.execute("INSERT IGNORE INTO crm_reglas (id, contenido) VALUES (1, %s)",
                    (json.dumps(reglas.cargar_semilla(), ensure_ascii=False, indent=2),))
