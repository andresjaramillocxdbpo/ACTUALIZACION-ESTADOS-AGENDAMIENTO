"""Instancias únicas por proceso (se crean en create_app)."""

from .ciclo import Runner
from .msal_session import DeviceLoginManager, MsalConfig, SessionStore
from .scheduler import Programador

store: SessionStore | None = None
msal_cfg: MsalConfig | None = None
login_manager: DeviceLoginManager | None = None
runner: Runner | None = None
programador: Programador | None = None


def init(app, iniciar_programador: bool):
    global store, msal_cfg, login_manager, runner, programador
    cfg = app.config
    store = SessionStore()
    msal_cfg = MsalConfig(cfg["MSAL_CLIENT_ID"], cfg["MSAL_AUTHORITY"], cfg["MSAL_SCOPES"])
    login_manager = DeviceLoginManager(store, msal_cfg)
    runner = Runner(store, msal_cfg, cfg["AGENDA_URL"])
    programador = Programador(runner)
    if iniciar_programador:
        programador.start()
