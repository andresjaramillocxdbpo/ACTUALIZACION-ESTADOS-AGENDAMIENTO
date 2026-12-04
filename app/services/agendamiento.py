"""Cliente de moduloagenda (portado de bots/agendamiento/bot_agentam/rpa_agendamiento.py).

Contiene el login con doble factor (PIN) y la consulta/parseo de una OT.
La orquestación (qué OTs, con qué usuario, dónde se guardan) está en runner.py.
"""

import re
import json
import time
import base64
import urllib3
import hashlib
import requests
import threading
from lxml import etree
from lxml import html as lhtml
from requests.adapters import HTTPAdapter



urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Regex compilados una sola vez (antes se recompilaban por cada OT)
RE_NO_DIGITO = re.compile(r"\D")
RE_ESPACIOS = re.compile(r"\s+")
RE_CSRF = re.compile(r"LoginCsrf\('([^']+)'\)")
RE_INPUT = re.compile(r"<input[^>]*>")
RE_INPUT_HIDDEN = re.compile(r'<input[^>]*type="hidden"[^>]*>')
RE_NAME = re.compile(r'name="([^"]+)"')
RE_VALUE = re.compile(r'value="([^"]*)"')
RE_TEXT_INPUTS = re.compile(r'<input[^>]*name="([^"]+)"[^>]*type="(text|password)"[^>]*>')

CAMPOS = [
    "ot",
    "No. Cuenta:",
    "Estado Visita:",
    "Fecha Programada :",
    "Resultado de la Visita :",
    "Franja Suscriptor :",
    "Nombre del Técnico :",
    "Notas :",
    "Nombre del Aliado :",
    "Telefonos",
]

# moduloagenda atiende las peticiones de una misma sesión de a una (PHP), así que
# una consulta puede esperar en fila: lectura de hasta 90 s antes de darla por fallida.
TIMEOUT = (10, 90)   # (conexion, lectura) en segundos
# Reintentos inmediatos dentro de la misma consulta. Los demás los hace el ciclo
# (ciclo.py) con pausas crecientes, hasta que moduloagenda responda.
REINTENTOS = 1

# Cabeceras de un Chrome real en Windows, para que las solicitudes se vean como
# las de un navegador. Al cambiar la version, mantener coherentes UA y sec-ch-ua.
CHROME_VERSION = "143"
HEADERS_NAVEGADOR = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) Chrome/{CHROME_VERSION}.0.0.0 Safari/537.36"
    ),
    "Accept": (
        "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
        "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
    ),
    "Accept-Language": "es-CO,es;q=0.9,es-419;q=0.8,en;q=0.7",
    # Sin br/zstd: requests no los descomprime sin librerias extra.
    "Accept-Encoding": "gzip, deflate",
    "Connection": "keep-alive",
    "Cache-Control": "max-age=0",
    "Upgrade-Insecure-Requests": "1",
    "sec-ch-ua": (
        f'"Google Chrome";v="{CHROME_VERSION}", "Chromium";v="{CHROME_VERSION}", '
        '"Not A(Brand";v="24"'
    ),
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
}


def headers_formulario(base, referer):
    """Envio de un formulario HTML (POST de navegacion)."""
    return {
        "Origin": base,
        "Referer": referer,
        "Content-Type": "application/x-www-form-urlencoded",
    }


def headers_ajax(referer):
    """Peticion XHR/fetch hecha por JavaScript de la pagina."""
    return {
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": referer,
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-User": None,  # None elimina la cabecera por defecto de la Session
        "Upgrade-Insecure-Requests": None,
        "Cache-Control": None,
    }


def limpiar_texto(texto):
    if not texto:
        return ""
    return RE_ESPACIOS.sub(" ", str(texto)).strip()


def _partes(el):
    """
    Textos descendientes, sin comentarios (equivale a las strings de BeautifulSoup).

    De un comentario se ignora su contenido pero NO el texto que va despues
    (su 'tail'), que si es texto del documento: <td>1<!--x-->2</td> -> "1", "2".
    """
    for nodo in el.iter():
        if not isinstance(nodo, (etree._Comment, etree._ProcessingInstruction)):
            if nodo.text:
                yield nodo.text
        if nodo is not el and nodo.tail:
            yield nodo.tail


def texto_pegado(el):
    """Equivale a get_text(strip=True) de BeautifulSoup: cada trozo recortado, unidos sin separador."""
    return "".join(p.strip() for p in _partes(el) if p.strip())


def texto_espaciado(el):
    """Equivale a get_text(' ', strip=True) + limpiar_texto()."""
    return RE_ESPACIOS.sub(" ", " ".join(p.strip() for p in _partes(el) if p.strip())).strip()


def _primer_hermano(el, tag):
    """Primer hermano posterior con esa etiqueta (equivale a find_next_sibling)."""
    for hermano in el.itersiblings(tag):
        return hermano
    return None


def _tiene_clase(el, clase):
    return clase in (el.get("class") or "").split()


def extraer_numeros_unicos(root):
    """Celulares (10 digitos, empiezan en 3) del fieldset de confirmacion."""
    numeros = []
    vistos = set()

    for fieldset in root.iter("fieldset"):
        if not _tiene_clase(fieldset, "groups-confirmacion"):
            continue

        for inp in fieldset.iter("input"):
            valor = inp.get("value")
            if valor is None:
                continue
            valor = valor.strip()
            if not valor:
                continue

            solo_digitos = RE_NO_DIGITO.sub("", valor)
            if len(solo_digitos) < 10:
                continue

            candidato = solo_digitos[-10:]
            if candidato.startswith("3") and candidato not in vistos:
                vistos.add(candidato)
                numeros.append(candidato)

        break  # BeautifulSoup usaba solo el primer fieldset que encontraba

    return ", ".join(numeros)


def get_respuesta(html, logger=print):
    """
    Extrae todos los campos con UNA sola pasada de parseo, con lxml directo.

    Antes se construia el arbol dos veces sobre el mismo HTML (aqui y dentro de
    extraer_numeros_unicos) usando BeautifulSoup con html.parser: ~23 ms por OT
    en Python puro. lxml parsea en C y libera el GIL -> ~1.3 ms por OT y los
    hilos si aprovechan varios nucleos en vez de pelearse por el GIL.
    """
    datos = {
        "No. Cuenta:": "",
        "Estado Visita:": "",
        "Fecha Programada :": "",
        "Resultado de la Visita :": "",
        "Franja Suscriptor :": "",
        "Nombre del Técnico :": "",
        "Notas :": "",
        "Nombre del Aliado :": "",
        "Telefonos": "",
    }

    if not html or not html.strip():
        return datos

    try:
        root = lhtml.fromstring(html)
    except Exception as e:
        logger(f"Error parseando HTML: {e}")
        return datos

    # Un solo recorrido del arbol para clasificar los nodos que interesan
    casillas = []
    ths = []
    visita = None

    for el in root.iter():
        tag = el.tag
        if not isinstance(tag, str):
            continue

        if tag == "th":
            ths.append(el)
        elif tag == "div" and visita is None and el.get("id") == "visita":
            visita = el

        if _tiene_clase(el, "infocasillas"):
            casillas.append(el)

    # Se respeta el orden del codigo original: infocasillas, luego th, luego #visita
    for el in casillas:
        etiqueta = texto_pegado(el)
        if etiqueta in datos:
            sig = _primer_hermano(el, "div")
            if sig is not None:
                datos[etiqueta] = texto_pegado(sig)

    for th in ths:
        etiqueta = texto_pegado(th)
        if etiqueta in datos:
            td = _primer_hermano(th, "td")
            if td is not None:
                datos[etiqueta] = texto_pegado(td)

    # Dentro de #visita, franja y notas se leen por posicion th[i] -> td[i]
    if visita is not None:
        for tr in visita.iter("tr"):
            ths = list(tr.iter("th"))
            if not ths:
                continue
            tds = list(tr.iter("td"))
            for i, th in enumerate(ths):
                if i >= len(tds):
                    continue
                etiqueta = texto_pegado(th)
                if etiqueta == "Franja Suscriptor :":
                    datos["Franja Suscriptor :"] = texto_pegado(tds[i])
                elif etiqueta == "Notas :":
                    datos["Notas :"] = texto_espaciado(tds[i])

    try:
        datos["Telefonos"] = extraer_numeros_unicos(root)
    except Exception as e:
        logger(f"Error extrayendo telefonos: {e}")
        datos["Telefonos"] = ""

    return datos

class Agendamiento:
    def __init__(self, base_url, logger=print, pin_provider=None, hilos=4, pin_manual=None):
        self.base_url = base_url.rstrip("/")
        self.logger = logger
        # En el servidor no hay consola: sin pin_manual, si el PIN no llega el login falla.
        self.pin_manual = pin_manual
        self.pin_provider = pin_provider or pin_manual
        if self.pin_provider is None:
            raise ValueError("Se requiere un pin_provider (sesión de correo)")
        self.hilos = max(1, int(hilos))

        self.session = self._nueva_session()
        self._local = threading.local()

        self.csrf_data = None
        self.hidden_field = None
        self.user_field = None
        self.pass_field = None
        self.use_sha512 = False
        self.tipo_red = "RES"

    def _nueva_session(self):
        """
        Session con pool dimensionado al numero de hilos.

        El pool por defecto de requests es de 10 conexiones; al pasarlo, urllib3
        descarta y reabre sockets (nuevo TLS handshake por OT). Con pool_maxsize
        acorde a los hilos, las conexiones se reutilizan.
        """
        s = requests.Session()
        s.verify = False
        s.headers.update(HEADERS_NAVEGADOR)
        pool = max(10, self.hilos + 4)
        adapter = HTTPAdapter(pool_connections=pool, pool_maxsize=pool, max_retries=0)
        s.mount("https://", adapter)
        s.mount("http://", adapter)
        return s

    def session_hilo(self):
        """
        Una Session por hilo, compartiendo las cookies del login.

        requests.Session no es thread-safe: varios hilos usando el mismo objeto
        se serializan en el pool y pueden pisarse las cookies. Cada hilo tiene
        la suya y todas apuntan al mismo cookiejar autenticado.
        """
        s = getattr(self._local, "session", None)
        if s is None:
            s = self._nueva_session()
            s.cookies = self.session.cookies  # sesion autenticada compartida
            self._local.session = s
        return s

    def log(self, msg):
        if self.logger:
            self.logger(msg)

    def extract_login_fields(self, html):
        csrf_match = RE_CSRF.search(html)
        if not csrf_match:
            raise Exception("CSRF token not found")

        csrf_token = csrf_match.group(1)
        missing_padding = len(csrf_token) % 4
        if missing_padding:
            csrf_token += "=" * (4 - missing_padding)

        try:
            decoded = base64.b64decode(csrf_token).decode("utf-8")
            self.csrf_data = json.loads(decoded)
        except Exception as e:
            self.log(f"Error decoding CSRF token: {e}")
            self.log(f"CSRF token (raw): {csrf_token}")
            raise

        hidden_inputs = RE_INPUT_HIDDEN.findall(html)
        hidden_field = None

        for inp in hidden_inputs:
            name_match = RE_NAME.search(inp)
            value_match = RE_VALUE.search(inp)
            if name_match and value_match:
                name = name_match.group(1)
                value = value_match.group(1)
                if name != "data" and len(value) > 20:
                    hidden_field = {"name": name, "value": value}
                    break

        if not hidden_field and hidden_inputs:
            for inp in hidden_inputs:
                name_match = RE_NAME.search(inp)
                value_match = RE_VALUE.search(inp)
                if name_match and value_match:
                    hidden_field = {"name": name_match.group(1), "value": value_match.group(1)}
                    break

        user_field = self.csrf_data.get("userName", "")
        pass_field = self.csrf_data.get("password", "")

        if not user_field or not pass_field:
            for name, type_ in RE_TEXT_INPUTS.findall(html):
                if type_ == "text" and not user_field:
                    user_field = name
                elif type_ == "password" and not pass_field:
                    pass_field = name

        self.hidden_field = hidden_field
        self.user_field = user_field
        self.pass_field = pass_field

        return {
            "userField": user_field,
            "passField": pass_field,
            "dataValue": self.csrf_data.get("data", ""),
            "hiddenField": hidden_field,
        }

    def verifica_estado(self, cad):
        return "".join(chr(104 ^ ord(char)) for char in cad)

    def get_hash_algorithm(self, username):
        url = f"{self.base_url}/validaRedUsuario.php"
        headers = headers_ajax(f"{self.base_url}/index.php")

        try:
            response = self.session.get(
                url, params={"usuario": username}, headers=headers, timeout=TIMEOUT
            )
            if response.status_code != 200:
                self.log(f"Warning: validaRedUsuario.php returned {response.status_code}")
                self.tipo_red = "RES"
                return False

            data = response.json()
            if data:
                self.tipo_red = data[0].get("RED", "RES")

                if "CANT_PASS" in data[0]:
                    cant_pass = int(data[0]["CANT_PASS"])
                    self.use_sha512 = cant_pass > 40
                    self.log(
                        f"Algoritmo: {'SHA-512' if self.use_sha512 else 'SHA-1'} "
                        f"(CANT_PASS={cant_pass})"
                    )
                    return self.use_sha512
        except Exception as e:
            self.log(f"Error consultando validaRedUsuario.php: {e}")
            self.tipo_red = "RES"

        self.use_sha512 = False
        return False

    def calculate_data(self, password):
        if self.use_sha512:
            return hashlib.sha512(password.encode("utf-8")).hexdigest()
        return hashlib.sha1(password.encode("utf-8")).hexdigest()

    @staticmethod
    def _credenciales_invalidas(texto):
        """El servidor responde esta pagina cuando usuario/clave no coinciden."""
        return (
            "incorrectas" in texto
            or "usuario o contrase" in texto
            or "clave incorrecta" in texto
        )

    @staticmethod
    def _login_sigue_visible(texto):
        """Sigue mostrandose el formulario de ingreso -> no se autentico."""
        return "logincsrf" in texto or "id='registro'" in texto or 'id="registro"' in texto

    @staticmethod
    def _autenticado(texto):
        """
        Marca de pagina autenticada. 'menu'/'bienvenido' SOLO son fiables cuando
        antes se descarto la pagina de error (que tambien trae el menu) y la de
        login (que no trae 'menu'). Por eso estas comprobaciones van en orden.
        """
        return "menu" in texto or "bienvenido" in texto

    @staticmethod
    def _mensaje_visible(html):
        texto = RE_ESPACIOS.sub(" ", re.sub(r"<[^>]+>", " ", html)).strip()
        return texto[:200]

    def login(self, username, password):
        s = self.session
        base = self.base_url

        self.log("1. Cargando index")
        r = s.get(f"{base}/index.php", timeout=TIMEOUT)

        inputs = {}
        for inp in RE_INPUT.findall(r.text):
            name = RE_NAME.search(inp)
            if not name:
                continue
            value = RE_VALUE.search(inp)
            inputs[name.group(1)] = value.group(1) if value else ""

        fields = self.extract_login_fields(r.text)

        self.log("2. Hash usuario")
        self.get_hash_algorithm(username)

        payload = dict(inputs)
        payload[fields["userField"]] = username
        payload[fields["passField"]] = password
        payload["tipoRed"] = self.tipo_red
        payload["data"] = self.calculate_data(password)
        payload["segPass"] = "1" if self.use_sha512 else "0"
        payload["Submit"] = "Ingresar"

        self.log("3. Enviando login")
        r = s.post(
            f"{base}/Login.php",
            data=payload,
            headers=headers_formulario(base, f"{base}/index.php"),
            allow_redirects=True,
            timeout=TIMEOUT,
        )

        self.log(f"Login status: {r.status_code} -> {r.url}")

        texto = r.text.lower()

        # 1) Credenciales rechazadas: fallar fuerte (antes esto pasaba
        #    desapercibido porque la pagina de error tambien contiene 'menu').
        if self._credenciales_invalidas(texto):
            raise RuntimeError(
                "Credenciales incorrectas: el usuario o la contraseña no son "
                "válidos. Verifique la clave (puede haber vencido) ingresando "
                "manualmente en el navegador."
            )

        # 2) Sigue el formulario de login: hubo otro rechazo (aviso, campo, etc.)
        if self._login_sigue_visible(texto):
            raise RuntimeError(
                "El login no fue aceptado: " + (self._mensaje_visible(r.text) or
                "revise usuario y clave.")
            )

        # 3) Ya autenticado sin 2FA
        if self._autenticado(texto):
            self.log("Login directo OK")
            return True

        self.log("4. canalPin")
        s.get(f"{base}/canalPin.php", headers={"Referer": r.url}, timeout=TIMEOUT)

        # Se marca el buzon ANTES de pedir el envio, para no leer un PIN viejo
        preparar = getattr(self.pin_provider, "preparar", None)
        if callable(preparar):
            preparar()

        self.log("5. Enviando PIN al correo")
        r = s.post(
            f"{base}/enviarPin.php",
            headers=headers_formulario(base, f"{base}/canalPin.php"),
            data={"twofa_channel": "EMAIL", "accion": "enviar"},
            timeout=TIMEOUT,
        )
        self.log(f"PIN enviado: {r.status_code}")

        self.log("6. Cargando validarPin")
        s.get(f"{base}/validarPin.php", headers={"Referer": r.url}, timeout=TIMEOUT)

        pin = self.pin_provider()

        # Si el PIN automatico no llego, se pide a mano en vez de fallar
        if not pin and self.pin_manual is not None and self.pin_manual is not self.pin_provider:
            self.log("PIN automatico no disponible: se pedira manualmente")
            pin = self.pin_manual()

        if not pin:
            self.log("No se obtuvo PIN")
            return False

        self.log("7. Validando PIN")
        r = s.post(
            f"{base}/validarPin.php",
            headers=headers_formulario(base, f"{base}/validarPin.php"),
            data={"pin": pin, "accion": "validar"},
            timeout=TIMEOUT,
        )
        self.log(f"Validar PIN: {r.status_code}")

        # El exito se decide llegando a una pagina AUTENTICADA, no por el texto de
        # la respuesta del PIN (que puede traer palabras como 'invalido'/'pin' en
        # instrucciones y daba falsos "PIN incorrecto").
        for _ in range(5):
            r2 = s.get(
                f"{base}/indexadmin.php",
                headers={"Referer": f"{base}/validarPin.php"},
                timeout=TIMEOUT,
            )
            texto = r2.text.lower()
            # La pagina de login NO contiene 'menu'; una autenticada si -> es fiable aqui.
            if self._autenticado(texto) and not self._login_sigue_visible(texto):
                self.log("Login correcto")
                return True
            time.sleep(1)

        # No se autentico: dar el motivo mas probable segun la respuesta del PIN
        texto_pin = r.text.lower()
        if "bloque" in texto_pin:
            raise RuntimeError(
                "Usuario bloqueado temporalmente por intentos de PIN. Espere ~10 min."
            )
        raise RuntimeError(
            "El PIN no fue aceptado (incorrecto o vencido). Solicite uno nuevo e "
            "intente otra vez."
        )

    def consultar_ot(self, numero_ot):
        url = f"{self.base_url}/MGW/MGW/Agendamiento/agendamiento.php"
        payload = {
            "TBorden": numero_ot,
            "Rbot": "O",
            "Env": "LOCAL",
            "submit": "Consultar",
        }

        headers = headers_formulario(self.base_url, url)

        s = self.session_hilo()
        ultimo_error = None

        for intento in range(REINTENTOS + 1):
            try:
                r = s.post(url, data=payload, headers=headers, timeout=TIMEOUT)
                r.raise_for_status()
                # Si la sesion caduco, el modulo responde el formulario de login:
                # devolverlo generaria una fila vacia en el CSV. Mejor fallar.
                if "LoginCsrf" in r.text or "id='Registro'" in r.text:
                    raise RuntimeError("sesión no autenticada (respondió el login)")
                return r.text
            except Exception as e:
                ultimo_error = e
                if intento < REINTENTOS:
                    time.sleep(3 * (intento + 1))

        raise ultimo_error

