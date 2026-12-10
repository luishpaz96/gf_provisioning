#!/usr/bin/env python3
import json
import os
import sys
import subprocess
import re
import shutil
import pexpect
import time
import select
import atexit
import uuid
import getpass
import threading
import collections
import shlex
import socket
import tempfile

# ==============================================================================
# CONFIGURACIÓN DE LOGGING Y TIEMPO TRASCURRIDO
# ==============================================================================
START_TIME = time.time()
# Los logs de cada corrida se guardan en la carpeta LOG_DIR (relativa al
# directorio desde donde se corre el script, igual que provisioning_state.json).
LOG_DIR = "provisioning_logs"

def _prepare_log_dir():
    """Crea LOG_DIR si no existe y devuelve la carpeta donde se escribira el
    log. Si la carpeta quedo con otro dueno (p. ej. creada por root) se
    intenta corregir con 'sudo -n chown'; si aun asi no se puede escribir,
    se usa el directorio actual para no perder el log."""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
    except OSError:
        pass
    if os.path.isdir(LOG_DIR) and not os.access(LOG_DIR, os.W_OK):
        sudo_user = os.environ.get('SUDO_USER', 'testusr')
        subprocess.run(["sudo", "-n", "chown", f"{sudo_user}:{sudo_user}", LOG_DIR],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.path.isdir(LOG_DIR) and os.access(LOG_DIR, os.W_OK):
        return LOG_DIR
    return "."

LOG_FILE_PATH = os.path.join(
    _prepare_log_dir(),
    f"provisioning_execution_{time.strftime('%Y%m%d_%H%M%S')}.log",
)

class DualLogger:
    """Duplica la salida estándar (stdout) y de error (stderr) hacia la terminal y un archivo de log."""
    def __init__(self, filepath):
        self.terminal = sys.stdout
        self.logfile = open(filepath, "a", encoding="utf-8")

    def write(self, message):
        self.terminal.write(message)
        if self.logfile and not self.logfile.closed:
            self.logfile.write(message)
        self.flush()

    def flush(self):
        self.terminal.flush()
        if self.logfile and not self.logfile.closed:
            self.logfile.flush()

    def close(self):
        if self.logfile and not self.logfile.closed:
            self.logfile.flush()
            os.fsync(self.logfile.fileno())  # Fuerza la escritura física en disco
            self.logfile.close()

# Redireccionamos stdout y stderr desde el inicio
logger_instance = DualLogger(LOG_FILE_PATH)
sys.stdout = logger_instance
sys.stderr = logger_instance

def _format_duration(total_seconds):
    """Formatea segundos como 'Xh Ym Zs' / 'Ym Zs' / 'Zs'."""
    total_seconds = int(total_seconds)
    hours, rem = divmod(total_seconds, 3600)
    minutes, seconds = divmod(rem, 60)
    if hours > 0:
        return f"{hours} h {minutes} min {seconds} s"
    if minutes > 0:
        return f"{minutes} min {seconds} s"
    return f"{seconds} s"

_final_summary_done = False

def log_final_summary():
    """Calcula el tiempo transcurrido, lo acumula en provisioning_state.json y
    escribe el resumen final en el log antes de salir o reiniciar. Es
    idempotente: si ya se ejecuto (p. ej. antes del reboot), la llamada de
    atexit no hace nada."""
    global _final_summary_done
    if _final_summary_done:
        return
    _final_summary_done = True

    elapsed_seconds = int(time.time() - START_TIME)
    total_seconds = record_total_elapsed_time()

    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    summary = (
        f"\n======================================================================\n"
        f" [LOG CLOSED] Fecha: {timestamp}\n"
        f" [LOG CLOSED] Tiempo de esta corrida: {_format_duration(elapsed_seconds)}\n"
    )
    if total_seconds is not None:
        summary += (
            f" [LOG CLOSED] Tiempo total acumulado del provisioning: "
            f"{_format_duration(total_seconds)}\n"
        )
    summary += (
        f" [LOG CLOSED] Log guardado en: {LOG_FILE_PATH}\n"
        f"======================================================================\n"
    )
    print(summary)
    logger_instance.close()

# Garantiza que el resumen y cierre de archivo se ejecuten siempre (falle o termine normal)
atexit.register(log_final_summary)

# ==============================================================================
# VARIABLES GLOBALES
# ==============================================================================
STATE_FILE = "provisioning_state.json"
# SUDO_PASSWORD y MIRROR_PASSWORD ya NO viven aqui como texto plano.
# Se piden interactivamente (una sola vez) en ensure_credentials() y se
# guardan en STATE_FILE; estas variables globales se llenan en tiempo de
# ejecucion antes de que cualquier otra funcion las use. VAULT_PASSWORD
# se queda hardcodeada aqui por decision explicita.
SUDO_PASSWORD = None
MIRROR_PASSWORD = None
VAULT_PASSWORD = r"/!X6i8n0+cxK$v3m4tQ-"
DEFAULT_NOMACHINE_URL = "https://download.nomachine.com/download/9.8/Linux/nomachine_9.8.2_1_amd64.deb"
GOOGLE_SIGNING_KEY_URL = "https://dl.google.com/linux/linux_signing_key.pub"
GOOGLE_CHROME_TRUSTED_GPG = "/etc/apt/trusted.gpg.d/google-chrome.gpg"

# Red de produccion (PASO 2). La conexion 'SFC' se crea UNA sola vez y en
# corridas siguientes solo se corrige/reactiva (antes cada corrida hacia
# 'nmcli con add' y se acumulaban perfiles 'SFC' duplicados en eno1).
SFC_CONN_NAME = "SFC"
SFC_IFACE = "eno1"
SFC_GATEWAY = "172.24.125.1"
SFC_DNS = "8.8.8.8"

def print_ascii_fail(message="Se detecto un error durante la ejecucion."):
    """Banner compacto de FALLO (rojo). 'message' describe que fallo
    especificamente -- esta funcion se usa desde muchos pasos distintos
    del script (no solo Ansible), asi que el mensaje debe ser generico
    por default y cada llamada puede pasar contexto especifico."""
    red = "\033[91m\033[1m"
    reset = "\033[0m"
    width = 66
    print(f"\n{red}┌{'─' * width}┐{reset}")
    print(f"{red}│{'✗  FALLO'.center(width)}│{reset}")
    print(f"{red}├{'─' * width}┤{reset}")
    for line in [message, "Revisa el log de arriba para mas detalle."]:
        print(f"{red}│ {line[:width-2].ljust(width-2)} │{reset}")
    print(f"{red}└{'─' * width}┘{reset}\n")

def print_ascii_pass(message="apt + Ansible Playbook: OK."):
    """Banner compacto de EXITO (verde). Se usa tras confirmar que tanto
    el pre-flight de apt/mirror como el ansible-playbook terminaron sin
    tareas fallidas."""
    green = "\033[92m\033[1m"
    reset = "\033[0m"
    width = 66
    print(f"\n{green}┌{'─' * width}┐{reset}")
    print(f"{green}│{'✓  OK'.center(width)}│{reset}")
    print(f"{green}├{'─' * width}┤{reset}")
    print(f"{green}│ {message[:width-2].ljust(width-2)} │{reset}")
    print(f"{green}└{'─' * width}┘{reset}\n")

_state_perms_fixed = False

def _sudo_chown_noninteractive(path):
    """chown del archivo al usuario real SIN pedir contrasena nunca
    ('sudo -n'). Devuelve True si quedo corregido."""
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    res = subprocess.run(["sudo", "-n", "chown", f"{sudo_user}:{sudo_user}", path],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return res.returncode == 0

def fix_state_file_permissions():
    """Corrige el ownership de STATE_FILE una sola vez por ejecucion."""
    global _state_perms_fixed
    if _state_perms_fixed:
        return
    if os.path.exists(STATE_FILE):
        # 'sudo -n': nunca pide contrasena. Si sudo aun no esta activo, falla
        # en silencio y se reintenta en la siguiente llamada (ya con sudo).
        if _sudo_chown_noninteractive(STATE_FILE):
            _state_perms_fixed = True

def _atomic_write_json(filepath, data):
    """Escribe 'data' como JSON de forma atomica: primero a un archivo
    temporal, luego reemplaza el destino con os.replace() (atomico en
    POSIX), evitando dejar el archivo truncado si el proceso se interrumpe
    a mitad de la escritura. Deja ademas un respaldo '<filepath>.bak' del
    contenido previo."""
    if os.path.exists(filepath):
        try:
            shutil.copyfile(filepath, filepath + ".bak")
        except Exception as e:
            print(f"[!] Advertencia: no se pudo generar el respaldo de '{filepath}' ({e}).")
    tmp_path = f"{filepath}.tmp.{os.getpid()}"
    with open(tmp_path, "w") as f:
        json.dump(data, f, indent=4)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, filepath)

def _load_json_state(filepath):
    """Carga el JSON de 'filepath'. Si esta corrupto, intenta recuperarlo
    desde '<filepath>.bak'; si tampoco es posible, falla con un mensaje
    claro en vez de propagar el JSONDecodeError."""
    if not os.path.exists(filepath):
        return {"flags": {}, "config": {}}
    try:
        with open(filepath, "r") as f:
            return json.load(f)
    except json.JSONDecodeError as e:
        backup_path = filepath + ".bak"
        print(f"[!] Advertencia: '{filepath}' esta corrupto (JSON invalido: {e}).")
        if os.path.exists(backup_path):
            try:
                with open(backup_path, "r") as f:
                    data = json.load(f)
                print(f"[*] Se recupero el respaldo '{backup_path}' correctamente. "
                      f"Puede faltar el ultimo cambio que no llego a guardarse.")
                return data
            except json.JSONDecodeError:
                print(f"[!] El respaldo '{backup_path}' tambien esta corrupto.")
        raise RuntimeError(
            f"El archivo de estado '{filepath}' esta corrupto (JSON invalido) y no se "
            f"pudo recuperar desde su respaldo ('{backup_path}'). Revisalo/corregilo "
            f"manualmente, o borralo si preferis empezar de cero para este archivo, "
            f"antes de volver a correr el script."
        ) from e

def load_state():
    fix_state_file_permissions()
    return _load_json_state(STATE_FILE)

# ------------------------------------------------------------------------------
# TIEMPO TOTAL ACUMULADO (en STATE_FILE, bajo la llave "tiempo_total")
# ------------------------------------------------------------------------------
# El provisioning se reanuda en varias corridas (reboots, fallos, Ctrl+C), asi
# que el tiempo total es la SUMA de todas las corridas. Al primer guardado de
# esta corrida se lee el acumulado previo del disco (_elapsed_base) y, a partir
# de ahi, CADA save_state() escribe base + tiempo de esta corrida. Asi el
# conteo queda actualizado en cada paso completado (sobrevive a un reboot o a
# un corte de luz) y no se pierde aunque alguna funcion guarde un dict de
# estado leido antes.
TOTAL_TIME_KEY = "tiempo_total"
_elapsed_base = None  # (segundos acumulados antes de esta corrida, corridas previas)

def _ensure_elapsed_base():
    global _elapsed_base
    if _elapsed_base is not None:
        return
    prev_seconds, prev_runs = 0, 0
    if os.path.exists(STATE_FILE):
        try:
            prev = _load_json_state(STATE_FILE).get(TOTAL_TIME_KEY, {}) or {}
            prev_seconds = int(prev.get("segundos", 0))
            prev_runs = int(prev.get("corridas", 0))
        except Exception as e:
            print(f"[!] Advertencia: no se pudo leer el tiempo total previo de {STATE_FILE} ({e}). "
                  f"Se cuenta desde cero.")
    _elapsed_base = (prev_seconds, prev_runs)

def _apply_total_elapsed(state):
    """Escribe en 'state' el tiempo total acumulado (previo + esta corrida)."""
    _ensure_elapsed_base()
    prev_seconds, prev_runs = _elapsed_base
    total = prev_seconds + int(time.time() - START_TIME)
    state[TOTAL_TIME_KEY] = {
        "segundos": total,
        "legible": _format_duration(total),
        "corridas": prev_runs + 1,
        "ultima_actualizacion": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    return total

def record_total_elapsed_time():
    """Guarda el tiempo total acumulado en STATE_FILE y lo devuelve (en
    segundos). Si STATE_FILE aun no existe (la corrida termino antes de
    guardar nada) no lo crea y devuelve None."""
    try:
        fix_state_file_permissions()
        if not os.path.exists(STATE_FILE):
            return None
        state = _load_json_state(STATE_FILE)
        total = _apply_total_elapsed(state)
        _atomic_write_json(STATE_FILE, state)
        return total
    except Exception as e:
        print(f"[!] Advertencia: no se pudo guardar el tiempo total en {STATE_FILE} ({e}).")
        return None

def save_state(state):
    fix_state_file_permissions()
    _ensure_elapsed_base()  # leer el acumulado previo ANTES de sobrescribir el archivo
    _apply_total_elapsed(state)
    _atomic_write_json(STATE_FILE, state)

def is_step_completed(step_name):
    state = load_state()
    return state.get("flags", {}).get(step_name, False)

def mark_step_completed(step_name, extra_config=None):
    state = load_state()
    state["flags"][step_name] = True
    if extra_config:
        state["config"].update(extra_config)
    save_state(state)
    print(f"[✓] Paso '{step_name}' completado y registrado en {STATE_FILE}.")

# ==============================================================================
# ESTADO DEDICADO DE TROSS_CONFIG (tross_config.json)
# ==============================================================================
# Las banderas y config de las 13 etapas de TROSS_CONFIG viven en su propio
# archivo, separado de provisioning_state.json: para rehacer el proceso del
# Tross desde cero alcanza con borrar tross_config.json, sin afectar el
# resto del estado del provisioning. 'tross_mac' sigue en el state file
# principal, ya que es un dato de entrada, no un progreso de este proceso.
TROSS_STATE_FILE = "tross_config.json"
_tross_state_perms_fixed = False

def fix_tross_state_file_permissions():
    """Analogo a fix_state_file_permissions() pero para TROSS_STATE_FILE."""
    global _tross_state_perms_fixed
    if _tross_state_perms_fixed:
        return
    if os.path.exists(TROSS_STATE_FILE):
        if _sudo_chown_noninteractive(TROSS_STATE_FILE):
            _tross_state_perms_fixed = True

def load_tross_state():
    fix_tross_state_file_permissions()
    return _load_json_state(TROSS_STATE_FILE)

def save_tross_state(state):
    fix_tross_state_file_permissions()
    _atomic_write_json(TROSS_STATE_FILE, state)

def is_tross_step_completed(step_name):
    state = load_tross_state()
    return state.get("flags", {}).get(step_name, False)

def mark_tross_step_completed(step_name, extra_config=None):
    state = load_tross_state()
    state["flags"][step_name] = True
    if extra_config:
        state["config"].update(extra_config)
    save_tross_state(state)
    print(f"[✓] Paso '{step_name}' completado y registrado en {TROSS_STATE_FILE}.")

def _prompt_password_twice(label):
    """Pide una contraseña dos veces (input oculto via getpass) hasta que
    ambas coincidan y no esten vacias. Se usa para no dejar contrasenas
    hardcodeadas en el codigo fuente."""
    while True:
        p1 = getpass.getpass(f"Ingresa la contraseña de {label}: ")
        if not p1:
            print("[!] La contraseña no puede estar vacia. Intenta de nuevo.\n")
            continue
        p2 = getpass.getpass(f"Confirma la contraseña de {label}: ")
        if p1 != p2:
            print("[!] Las contraseñas no coinciden. Intenta de nuevo.\n")
            continue
        return p1

def _is_root():
    return os.geteuid() == 0


def _sudo_password_is_valid(password):
    """Valida la contrasena contra sudo IGNORANDO la cache ('-k'), sin
    shell y sin que la contrasena aparezca en la linea de comandos."""
    if _is_root():
        return True
    try:
        res = subprocess.run(["sudo", "-S", "-k", "-p", "", "-v"],
                             input=password + "\n", capture_output=True,
                             text=True, timeout=15)
        return res.returncode == 0
    except Exception:
        return False


def _sudo_with_password(args, timeout=30):
    """Corre 'sudo <args>' pasando SUDO_PASSWORD por stdin (sin shell, sin
    'echo' en la linea de comandos: soporta cualquier caracter especial)."""
    return subprocess.run(["sudo", "-S", "-p", ""] + list(args),
                          input=(SUDO_PASSWORD or "") + "\n",
                          capture_output=True, text=True, timeout=timeout)


def _read_stored_credentials():
    """Lee las credenciales guardadas. Si el state file no es legible
    (por ejemplo, quedo con dueno root de una corrida anterior), devuelve
    (None, None, False) para que se pida sudo y se corrija el dueno."""
    try:
        state = load_state()
    except PermissionError:
        return None, None, False
    creds = state.get("config", {}).get("_credentials", {})
    return creds.get("sudo_password"), creds.get("mirror_password"), True


def ensure_credentials():
    """Lo PRIMERO que corre el programa. Garantiza que:

      * La contrasena de sudo y la del Git-Mirror se piden UNA sola vez
        (la primera corrida en el equipo) y se guardan en STATE_FILE
        (chmod 600). En corridas siguientes (o tras reinicios) se cargan
        sin preguntar nada.
      * La contrasena de sudo se VALIDA antes de guardarla: si se escribe
        mal, se vuelve a pedir ahi mismo en vez de fallar mas adelante.
        Si la contrasena guardada dejo de funcionar (se cambio), se pide
        de nuevo una sola vez y se actualiza.
      * sudo queda activado al terminar, sin mas interaccion.

    VAULT_PASSWORD se queda hardcodeada en el codigo por decision
    explicita -- esta funcion no la toca.
    """
    global SUDO_PASSWORD, MIRROR_PASSWORD

    stored_sudo, stored_mirror, readable = _read_stored_credentials()

    if stored_sudo and not _sudo_password_is_valid(stored_sudo):
        print("[!] La contrasena de sudo guardada ya no es valida. Se pedira de nuevo.")
        stored_sudo = None

    if stored_sudo and stored_mirror:
        SUDO_PASSWORD, MIRROR_PASSWORD = stored_sudo, stored_mirror
        print("[=] Credenciales cargadas desde el state file (no se pide nada).")
        _activate_sudo()
        return

    print("--- Configuracion de credenciales (solo se pide una vez) ---\n")

    while not stored_sudo:
        candidate = _prompt_password_twice("sudo (usuario local del equipo)")
        if _sudo_password_is_valid(candidate):
            stored_sudo = candidate
        else:
            print("[!] sudo rechazo esa contrasena. Intenta de nuevo.\n")
    SUDO_PASSWORD = stored_sudo
    _activate_sudo()

    if not readable:
        # Ya con sudo activo corregimos el dueno y volvemos a leer.
        fix_state_file_permissions()
        _, stored_mirror_retry, _ = _read_stored_credentials()
        stored_mirror = stored_mirror or stored_mirror_retry

    MIRROR_PASSWORD = stored_mirror or _prompt_password_twice(
        "del usuario 'testusr' en el Git-Mirror (172.24.125.2)")

    state = load_state()
    state.setdefault("config", {})["_credentials"] = {
        "sudo_password": SUDO_PASSWORD,
        "mirror_password": MIRROR_PASSWORD,
    }
    save_state(state)

    # El state file contiene contrasenas en texto plano: restringimos su
    # lectura al dueno del archivo como mitigacion minima.
    try:
        os.chmod(STATE_FILE, 0o600)
    except PermissionError:
        subprocess.run(["sudo", "-n", "chmod", "600", STATE_FILE], check=False)

    print(f"[✓] Credenciales guardadas en {STATE_FILE} (permisos 600).\n")


def _activate_sudo():
    """Activa (o refresca) las credenciales de sudo en cache de forma NO
    interactiva. Primero prueba 'sudo -n -v' (si la cache sigue viva no
    hace falta la contrasena); si no, usa SUDO_PASSWORD por stdin."""
    if _is_root():
        return True
    try:
        if subprocess.run(["sudo", "-n", "-v"], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, timeout=15).returncode == 0:
            return True
        if not SUDO_PASSWORD:
            return False
        res = _sudo_with_password(["-v"], timeout=15)
        if res.returncode != 0:
            print(f"[!] Advertencia: no se pudo activar/refrescar sudo automaticamente "
                  f"({res.stderr.strip()}).")
        return res.returncode == 0
    except Exception as e:
        print(f"[!] Advertencia: excepcion al activar/refrescar sudo automaticamente ({e}).")
        return False


_sudo_keepalive_stop = threading.Event()

def start_sudo_keepalive(interval=60):
    """Hilo en segundo plano que refresca sudo cada 'interval' segundos
    durante toda la ejecucion. Asi la cache de sudo (15 min por default)
    nunca expira a mitad de un paso largo y ningun comando con sudo vuelve
    a pedir la contrasena en la terminal."""
    if _is_root():
        return

    def _loop():
        while not _sudo_keepalive_stop.wait(interval):
            _activate_sudo()

    t = threading.Thread(target=_loop, name="sudo-keepalive", daemon=True)
    t.start()
    atexit.register(_sudo_keepalive_stop.set)

# sudo guarda la sesion POR TERMINAL: cada comando que se abre con pexpect
# corre en una terminal nueva y volveria a pedir la contrasena. Por eso a
# esos comandos se les antepone esto: activa sudo en esa terminal con la
# contrasena (pasada por una variable de entorno que se borra enseguida y
# nunca aparece en la linea de comandos) antes de correr el comando.
_SUDO_PRIME = ('printf \'%s\\n\' "$GF_SUDO_PW" | sudo -S -p "" -v >/dev/null 2>&1; '
               'unset GF_SUDO_PW; ')


def _sudo_env():
    env = os.environ.copy()
    if SUDO_PASSWORD and not _is_root():
        env["GF_SUDO_PW"] = SUDO_PASSWORD
    return env


def _spawn_bash(cmd, **kwargs):
    """pexpect.spawn('bash -c cmd') con sudo ya activo dentro de la nueva
    terminal, para que los 'sudo' del comando (o de los scripts que llama)
    no vuelvan a pedir contrasena. Si aun asi apareciera un prompt, los
    llamadores lo siguen contestando solos."""
    if SUDO_PASSWORD and not _is_root():
        return pexpect.spawn("bash", ["-c", _SUDO_PRIME + cmd], env=_sudo_env(), **kwargs)
    return pexpect.spawn("bash", ["-c", cmd], **kwargs)


def run_command(cmd, check=True):
    print(f"[CMD] {cmd}")
    res = subprocess.run(cmd, shell=True, stderr=subprocess.PIPE, text=True)
    if res.stderr:
        # El stdout del comando sigue heredando la terminal en vivo (como antes);
        # el stderr lo capturamos para poder reportarlo si el comando falla, y lo
        # reflejamos aqui para no perder warnings aunque el comando no falle.
        sys.stderr.write(res.stderr)
    if check and res.returncode != 0:
        err_detail = res.stderr.strip() if res.stderr else "(sin salida en stderr)"
        raise RuntimeError(f"Error ejecutando comando: {cmd} (rc={res.returncode}). stderr: {err_detail}")
    return res.returncode

def run_interactive(cmd, timeout=3600):
    print(f"[CMD Interactive] {cmd}")
    child = _spawn_bash(cmd, encoding="utf-8", timeout=timeout)
    child.logfile_read = sys.stdout

    while True:
        idx = child.expect([
            r"\[sudo\] password for .*:?",
            r"[pP]assword:",
            pexpect.EOF,
            pexpect.TIMEOUT
        ], timeout=timeout)

        if idx == 0 or idx == 1:
            child.sendline(SUDO_PASSWORD)
        elif idx == 2:
            break
        elif idx == 3:
            child.close()
            raise RuntimeError(f"Timeout en comando interactivo: {cmd}")

    child.close()
    if child.exitstatus != 0:
        raise RuntimeError(f"Error en comando interactivo: {cmd} (Exit code: {child.exitstatus})")
    return child.exitstatus

def _set_dhcp_host_mac(host_name, mac, expected_ip, conf_path="/etc/dhcp/dhcpd.conf"):
    """Actualiza unicamente la MAC de la entrada 'host <host_name> { ... }' en
    el dhcpd.conf, sin tocar el resto del archivo (indentacion, orden,
    fixed-address, comentarios ni otras lineas).

    Falla con un error claro si la entrada no existe, si hay mas de una, si
    el numero de lineas del archivo cambia o si, tras el cambio, la linea no
    contiene la MAC y la IP esperadas."""
    host_re = rf"host[[:space:]]+{host_name}[[:space:]]*\{{[[:space:]]*hardware[[:space:]]+ethernet"

    count_res = subprocess.run(
        ["sudo", "grep", "-cE", host_re, conf_path], capture_output=True, text=True
    )
    matches = int(count_res.stdout.strip() or 0)
    if matches != 1:
        print_ascii_fail(f"Se esperaba 1 entrada 'host {host_name}' en {conf_path} y hay {matches}.")
        raise RuntimeError(
            f"{conf_path} tiene {matches} entradas 'host {host_name} {{ hardware ethernet ... }}' "
            f"(se esperaba exactamente 1). No se modifico el archivo."
        )

    lines_before = subprocess.run(
        ["sudo", "wc", "-l", conf_path], capture_output=True, text=True
    ).stdout.split()[0]

    sed_cmd = (
        f"sudo sed -i -E 's/({host_re}[[:space:]]+)[^;]+;/\\1{mac};/' {conf_path}"
    )
    run_interactive(sed_cmd)

    lines_after = subprocess.run(
        ["sudo", "wc", "-l", conf_path], capture_output=True, text=True
    ).stdout.split()[0]
    if lines_before != lines_after:
        print_ascii_fail(f"El numero de lineas de {conf_path} cambio ({lines_before} -> {lines_after}).")
        raise RuntimeError(f"{conf_path} cambio de {lines_before} a {lines_after} lineas tras actualizar la MAC.")

    check_res = subprocess.run(
        ["sudo", "grep", "-E", host_re, conf_path], capture_output=True, text=True
    )
    host_line = check_res.stdout.strip()
    if mac.lower() not in host_line.lower() or expected_ip not in host_line:
        print_ascii_fail(f"La entrada 'host {host_name}' no quedo con la MAC/IP esperadas.")
        raise RuntimeError(
            f"Tras actualizar, la entrada de '{host_name}' es: '{host_line}' "
            f"(se esperaba MAC {mac} e IP {expected_ip})."
        )
    print(f"[✓] {host_line}")

def _retry_download(fn, description, max_retries=3, base_delay=10):
    """Reintenta con backoff exponencial una operacion de descarga/red
    (SCP, wget, etc.) que puede fallar de forma transitoria. 'fn' es un
    callable sin argumentos (usar lambda o functools.partial) que debe
    levantar una excepcion si la descarga fallo."""
    last_exc = None
    for attempt in range(1, max_retries + 1):
        try:
            return fn()
        except Exception as e:
            last_exc = e
            print(f"[!] Intento {attempt}/{max_retries} de '{description}' fallo: {e}")
            if attempt < max_retries:
                delay = base_delay * (2 ** (attempt - 1))
                print(f"[*] Reintentando '{description}' en {delay}s...")
                time.sleep(delay)
    raise RuntimeError(f"'{description}' fallo tras {max_retries} intentos. Ultimo error: {last_exc}")

def _download_google_signing_key():
    """Descarga la llave publica de Google a un archivo temporal y valida que
    de verdad sea una llave PGP. Devuelve la ruta del temporal.

    Antes se hacia 'wget -q ... | gpg --dearmor': si wget no bajaba nada (red
    caida o a medio levantar) el error de wget se perdia y solo se veia
    'gpg: no valid OpenPGP data found'. Ahora se fuerza IPv4 (el equipo no
    tiene ruta IPv6 y dl.google.com resuelve primero a IPv6), con timeout, y
    si falla se muestra el error real de wget."""
    fd, tmp = tempfile.mkstemp(prefix="google_signing_key_", suffix=".pub")
    os.close(fd)
    res = subprocess.run(
        ["wget", "--inet4-only", "--timeout=30", "--tries=2", "-nv",
         "-O", tmp, GOOGLE_SIGNING_KEY_URL],
        capture_output=True, text=True,
    )
    with open(tmp, "r", errors="replace") as f:
        content = f.read()
    if res.returncode != 0 or "BEGIN PGP PUBLIC KEY BLOCK" not in content:
        os.unlink(tmp)
        detail = (res.stderr or "").strip()[-500:] or "wget no devolvio contenido"
        raise RuntimeError(
            f"No se pudo descargar una llave PGP valida de {GOOGLE_SIGNING_KEY_URL} "
            f"(wget rc={res.returncode}, {len(content)} bytes): {detail}")
    return tmp


def install_google_signing_key(dest, dearmor=True, fatal=True,
                               description="descarga de llave GPG de Google"):
    """Instala la llave de Google en 'dest' (binaria con --dearmor, o el
    .asc tal cual). Con fatal=False, si no se puede, solo avisa y devuelve
    False en vez de detener el script."""
    def _do():
        tmp = _download_google_signing_key()
        try:
            if dearmor:
                run_command(f"sudo gpg --dearmor --yes -o {shlex.quote(dest)} {shlex.quote(tmp)}")
            else:
                run_command(f"sudo install -m 0644 {shlex.quote(tmp)} {shlex.quote(dest)}")
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    try:
        _retry_download(_do, description)
    except RuntimeError as e:
        if fatal:
            raise
        print(f"[!] Advertencia: {e}")
        print("[!] Se continua sin la llave de Google; apt solo ignorara el repo de Chrome "
              "por ahora (la llave se vuelve a instalar en el paso de Chrome).")
        return False
    print(f"[✓] Llave de Google instalada en {dest}.")
    return True


def _nmcli_connections():
    """[(name, uuid, device), ...] de 'nmcli connection show'."""
    res = subprocess.run(["nmcli", "-t", "-f", "NAME,UUID,DEVICE", "connection", "show"],
                         capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"No se pudo consultar NetworkManager: {res.stderr.strip()}")
    rows = []
    for line in res.stdout.splitlines():
        parts = [p.replace("\\:", ":") for p in re.split(r"(?<!\\):", line)]
        if len(parts) >= 3:
            rows.append((parts[0], parts[1], parts[2]))
    return rows


def _nmcli_device_field(field, iface=SFC_IFACE):
    res = subprocess.run(["nmcli", "-g", field, "device", "show", iface],
                         capture_output=True, text=True)
    return res.stdout.strip() if res.returncode == 0 else ""


def _configure_sfc_connection(ip_address):
    """Deja UNA sola conexion 'SFC' en eno1 con la IP estatica del rack y la
    activa solo si hace falta. Es idempotente: se puede correr N veces.

    - Si hay varias 'SFC' (de corridas anteriores), conserva la que esta
      activa en eno1 (o la primera) y borra las demas.
    - Si ya existe, la corrige con 'nmcli con modify' (no crea otra).
    - Si eno1 ya tiene 'SFC' activa con la IP correcta, no la reactiva (cada
      reactivacion tira la red unos segundos)."""
    print(f"[*] Configurando la conexion '{SFC_CONN_NAME}' en {SFC_IFACE} ({ip_address}/24)...")
    sfc = [(u, d) for n, u, d in _nmcli_connections() if n == SFC_CONN_NAME]
    sfc.sort(key=lambda row: row[1] != SFC_IFACE)  # la activa en eno1 primero

    settings = (f"ipv4.method manual ipv4.addresses {ip_address}/24 "
                f"ipv4.gateway {SFC_GATEWAY} ipv4.dns {SFC_DNS} connection.autoconnect yes")

    if not sfc:
        run_interactive(f'sudo nmcli con add type ethernet con-name "{SFC_CONN_NAME}" '
                        f'ifname {SFC_IFACE} {settings}')
        sfc = [(u, d) for n, u, d in _nmcli_connections() if n == SFC_CONN_NAME]
        if not sfc:
            raise RuntimeError(f"Se creo la conexion '{SFC_CONN_NAME}' pero no aparece en nmcli.")
    else:
        keep_uuid = sfc[0][0]
        for dup_uuid, _ in sfc[1:]:
            print(f"    [-] Borrando conexion '{SFC_CONN_NAME}' duplicada ({dup_uuid})...")
            run_interactive(f"sudo nmcli con delete uuid {dup_uuid}")
        print(f"    [=] '{SFC_CONN_NAME}' ya existe ({keep_uuid}); actualizando su configuracion...")
        run_interactive(f"sudo nmcli con modify uuid {keep_uuid} "
                        f"connection.interface-name {SFC_IFACE} {settings}")
        sfc = sfc[:1]

    sfc_uuid = sfc[0][0]
    active_conn = _nmcli_device_field("GENERAL.CONNECTION")
    current_ips = _nmcli_device_field("IP4.ADDRESS").replace(" | ", "\n").split()
    if active_conn == SFC_CONN_NAME and f"{ip_address}/24" in current_ips:
        print(f"[=] {SFC_IFACE} ya esta activa con '{SFC_CONN_NAME}' y {ip_address}/24. No se reactiva.")
    else:
        print(f"[*] Activando '{SFC_CONN_NAME}' en {SFC_IFACE} "
              f"(conexion actual: '{active_conn or 'ninguna'}')...")
        run_interactive(f"sudo nmcli -w 60 con up uuid {sfc_uuid} ifname {SFC_IFACE}")
    print(f"[✓] Conexion '{SFC_CONN_NAME}' lista en {SFC_IFACE} ({sfc_uuid}).")


def _run_sudo_capture(cmd, timeout=60):
    """Corre 'cmd' (puede llevar sudo) contestando el prompt de sudo y
    regresa (exit_code, salida). No lanza excepcion si el exit code != 0."""
    print(f"[CMD] {cmd}")
    child = _spawn_bash(cmd, encoding="utf-8", timeout=timeout)
    output = []
    while True:
        idx = child.expect([r"\[sudo\] password for .*:?", r"[pP]assword:",
                            pexpect.EOF, pexpect.TIMEOUT], timeout=timeout)
        output.append(child.before or "")
        if idx in (0, 1):
            child.sendline(SUDO_PASSWORD)
        elif idx == 2:
            break
        else:
            child.close(force=True)
            raise RuntimeError(f"Timeout ejecutando: {cmd}")
    child.close()
    text = "".join(output)
    if text.strip():
        print(text.rstrip())
    return child.exitstatus, text


def _restart_network_services(ip_address, timeout=90, interval=3):
    """Reinicia NetworkManager para refrescar la red despues de setear la IP
    del rack y espera a que eno1 vuelva a quedar con 'SFC' y la IP."""
    print("[*] Reiniciando servicios de red (NetworkManager) para refrescar la red...")
    run_interactive("sudo systemctl restart NetworkManager")
    reactivated = False
    deadline = time.time() + timeout
    while True:
        active_conn = _nmcli_device_field("GENERAL.CONNECTION")
        current_ips = _nmcli_device_field("IP4.ADDRESS").replace(" | ", "\n").split()
        if active_conn == SFC_CONN_NAME and f"{ip_address}/24" in current_ips:
            print(f"[✓] Red refrescada: {SFC_IFACE} activa con '{SFC_CONN_NAME}' ({ip_address}/24).")
            return
        if time.time() >= deadline:
            if reactivated:
                print_ascii_fail(f"{SFC_IFACE} no recupero la IP {ip_address} tras reiniciar la red.")
                raise RuntimeError(
                    f"Despues de reiniciar NetworkManager, {SFC_IFACE} no quedo con "
                    f"'{SFC_CONN_NAME}' y {ip_address}/24 (actual: '{active_conn or 'ninguna'}', "
                    f"IPs: {current_ips or 'ninguna'}).")
            print(f"    [!] {SFC_IFACE} no levanto sola; reactivando '{SFC_CONN_NAME}'...")
            run_interactive(f'sudo nmcli -w 60 con up id "{SFC_CONN_NAME}" ifname {SFC_IFACE}')
            reactivated = True
            deadline = time.time() + 30
            continue
        print(f"    [...] Esperando a que {SFC_IFACE} vuelva con {ip_address}. "
              f"Reintento en {interval}s...")
        time.sleep(interval)


def _arping_is_iputils():
    if not shutil.which("arping"):
        return False
    res = subprocess.run(["arping", "-V"], capture_output=True, text=True)
    return "iputils" in (res.stdout + res.stderr).lower()


def _check_duplicate_ip(ip_address, count=3):
    """Deteccion de IP duplicada (ARP DAD) en eno1: manda ARP probes por la
    IP del rack; si algun otro equipo de la red responde, la IP esta
    repetida y el paso se marca como FALLO."""
    print(f"--- Verificando que ningun otro equipo use {ip_address} en {SFC_IFACE} ---")
    if not _arping_is_iputils():
        print("[*] 'arping' (iputils) no esta instalado; instalando iputils-arping...")
        try:
            apt_install("iputils-arping")
        except Exception as e:
            print(f"[!] No se pudo instalar iputils-arping: {e}")
        if not _arping_is_iputils():
            print_ascii_fail("No se pudo validar IP duplicada: falta 'arping' (iputils-arping).")
            raise RuntimeError(
                "No esta disponible 'arping' de iputils para validar IP duplicada. "
                "Instala el paquete iputils-arping y vuelve a correr el paso.")

    rc, out = _run_sudo_capture(
        f"sudo arping -D -I {SFC_IFACE} -c {count} -w {count + 2} {ip_address}",
        timeout=count + 30)
    if rc == 0:
        _print_green_banner(f"SIN IP DUPLICADA: nadie mas usa {ip_address} en la red.")
        return
    if rc == 1:
        macs = sorted(set(re.findall(r"\[([0-9A-Fa-f:]{17})\]", out)))
        who = f" (MAC: {', '.join(macs)})" if macs else ""
        print_ascii_fail(f"IP DUPLICADA: otro equipo en la red ya usa {ip_address}{who}.")
        raise RuntimeError(
            f"La IP {ip_address} ya la usa otro equipo en la red{who}. Revisa que no haya "
            f"otro rack configurado con el mismo numero antes de continuar.")
    print_ascii_fail(f"No se pudo validar IP duplicada en {SFC_IFACE} (arping rc={rc}).")
    raise RuntimeError(f"arping fallo (rc={rc}) al validar IP duplicada de {ip_address}.")


def _can_connect_ipv4(host, port, timeout=5):
    try:
        addrs = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    except socket.gaierror:
        return False, "DNS no resuelve"
    last = "sin direcciones IPv4"
    for family, socktype, proto, _, sockaddr in addrs:
        try:
            with socket.socket(family, socktype, proto) as s:
                s.settimeout(timeout)
                s.connect(sockaddr)
            return True, sockaddr[0]
        except OSError as e:
            last = str(e)
    return False, last


def _wait_for_network(timeout=120, interval=5,
                      targets=(("us.archive.ubuntu.com", 80), ("dl.google.com", 443))):
    """Espera a que haya salida a internet (DNS + TCP por IPv4) antes de
    descargar nada. Despues de tocar la red, NetworkManager tarda unos
    segundos en dejarla lista; descargar en ese hueco era lo que hacia
    fallar la llave GPG y dejaba apt en 'Ign:'."""
    print(f"[*] Verificando salida a internet ({', '.join(h for h, _ in targets)})...")
    deadline = time.time() + timeout
    while True:
        results = [(h, *_can_connect_ipv4(h, p)) for h, p in targets]
        if all(ok for _, ok, _ in results):
            print("[✓] Red lista: " + ", ".join(f"{h} -> {info}" for h, _, info in results))
            return True
        pending = ", ".join(f"{h} ({info})" for h, ok, info in results if not ok)
        if time.time() >= deadline:
            print_ascii_fail(f"Sin salida a internet por {SFC_IFACE} tras {timeout}s.")
            for cmd in ("nmcli -f NAME,UUID,DEVICE,ACTIVE connection show",
                        f"ip -4 addr show {SFC_IFACE}", "ip -4 route", "resolvectl dns"):
                print(f"[diag] $ {cmd}")
                _run_live(cmd, tail_lines=1)
            raise RuntimeError(
                f"No hay salida a internet (sin respuesta de: {pending}). Revisa el cable de "
                f"{SFC_IFACE}, que la IP del rack no este repetida en otro equipo y que no "
                f"queden conexiones '{SFC_CONN_NAME}' duplicadas (nmcli con show).")
        print(f"    [...] Esperando red: {pending}. Reintento en {interval}s...")
        time.sleep(interval)


def set_ID():
    if is_step_completed("set_ID"):
        print("[=] Paso 'set_ID' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO 1: Configuracion de ID de Rack ---")
    rack_num_str = input("Ingresa el numero de rack (ej. 90 o 54): ").strip()
    
    if not rack_num_str.isdigit():
        raise ValueError("El numero de rack debe ser un valor numerico.")

    rack_num = int(rack_num_str)
    
    last_octet = rack_num + 99
    if last_octet > 254:
        raise ValueError(f"El octeto calculado ({last_octet}) excede el rango valido de IP.")
        
    ip_address = f"172.24.125.{last_octet}"
    hostname = f"ghostfish-ist-flg-{rack_num:03d}"

    config_data = {
        "rack_number": rack_num,
        "ip_address": ip_address,
        "hostname": hostname
    }

    print(f"\n[+] Rack Numero: {rack_num}")
    print(f"[+] IP Calculada: {ip_address}")
    print(f"[+] Hostname Asignado: {hostname}\n")

    mark_step_completed("set_ID", config_data)

def set_network():
    if is_step_completed("set_network"):
        print("[=] Paso 'set_network' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO 2: Configuracion de Red y Paquetes Base ---")
    state = load_state()
    ip_address = state.get("config", {}).get("ip_address")

    if not ip_address:
        raise RuntimeError("No se encontro la IP en la configuracion. Asegurate de correr 'set_ID' primero.")

    _configure_sfc_connection(ip_address)
    _restart_network_services(ip_address)
    _check_duplicate_ip(ip_address)
    _wait_for_network()

    # La llave de Google solo sirve para el repo de Chrome (que se reinstala
    # en fix_chrome, donde si es obligatoria). Si aqui falla, no se detiene
    # la instalacion de los paquetes base.
    print("[*] Verificando e importando llaves GPG faltantes para apt...")
    install_google_signing_key(GOOGLE_CHROME_TRUSTED_GPG, dearmor=True, fatal=False)

    apt_install([
        "openssh-server", "net-tools", "git", "sssd", "sssd-tools",
        "libpam-sss", "libnss-sss", "python3-pip",
    ])

    print("[*] Instalando dependencias iniciales de pip3...")
    run_interactive("sudo pip3 install colorlog jsonpickle google.cloud --upgrade")

    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    user_home = f"/home/{sudo_user}"
    ssh_key_path = os.path.join(user_home, ".ssh/id_rsa")
    
    if not os.path.exists(ssh_key_path):
        print("[*] Generando llaves SSH (ssh-keygen)...")
        cmd = f"ssh-keygen -t rsa -N \"\" -f {ssh_key_path}"
        run_command(cmd)
        print("[✓] Llaves SSH generadas exitosamente.")
    else:
        print(f"[=] La llave SSH ya existe en {ssh_key_path}. Omitiendo ssh-keygen...")

    mark_step_completed("set_network")

def _run_scp_from_mirror_once(remote_path, local_destination):
    mirror_ip = "172.24.125.2"
    cmd = f"scp testusr@{mirror_ip}:{remote_path} {local_destination}"
    print(f"[CMD] Copiando desde Mirror: {cmd}")

    child = pexpect.spawn(cmd, encoding="utf-8", timeout=30)
    
    while True:
        idx = child.expect([
            r"Are you sure you want to continue connecting \(yes/no/\[fingerprint\]\)\?",
            r"[pP]assword:",
            pexpect.EOF,
            pexpect.TIMEOUT
        ])
        
        if idx == 0:
            child.sendline("yes")
        elif idx == 1:
            child.sendline(MIRROR_PASSWORD)
        elif idx == 2:
            break
        elif idx == 3:
            child.close()
            raise RuntimeError(f"Timeout copiando {remote_path} desde el Git Mirror.")

    child.close()
    if child.exitstatus != 0:
        raise RuntimeError(f"Error transfiriendo {remote_path} desde el Git Mirror.")

def run_scp_from_mirror(remote_path, local_destination):
    """Wrapper con reintentos (backoff exponencial) sobre la copia SCP real,
    para tolerar caidas transitorias de red hacia el Git-Mirror."""
    _retry_download(
        lambda: _run_scp_from_mirror_once(remote_path, local_destination),
        f"SCP de {remote_path} desde el Git-Mirror"
    )

def gitconfig_cookie():
    if is_step_completed("gitconfig_cookie"):
        print("[=] Paso 'gitconfig_cookie' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO 3: Git Config & Security Repository Setup ---")
    state = load_state()
    ip_address = state.get("config", {}).get("ip_address")

    if not ip_address:
        raise RuntimeError("No se encontro la IP en la configuracion. Asegurate de correr 'set_ID' primero.")

    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    user_home = f"/home/{sudo_user}"

    run_scp_from_mirror("~/.gitconfig", f"{user_home}/")
    run_scp_from_mirror("~/.gitcookies", f"{user_home}/")

    sec_repo_path = os.path.join(user_home, "security-hardened-image")
    if not os.path.exists(sec_repo_path):
        print("[*] Clonando repo security-hardened-image...")
        clone_cmd = f"git clone https://mfg-partners.googlesource.com/security-hardened-image {sec_repo_path}"
        run_command(clone_cmd)
    else:
        print("[=] El repositorio 'security-hardened-image' ya existe. Omitiendo clonacion...")

    run_scp_from_mirror("security-read-flg.json", f"{user_home}/")
    mark_step_completed("gitconfig_cookie")

def flex_tag():
    if is_step_completed("flex_tag"):
        print("[=] Paso 'flex_tag' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO 4: Flex Tagging & Patch Script Setup ---")
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    user_home = f"/home/{sudo_user}"
    patch_script_path = os.path.join(user_home, "security-hardened-image/scripts/setup-patch.sh")

    if not os.path.exists(patch_script_path):
        raise FileNotFoundError(f"No se encontró el archivo: {patch_script_path}")

    with open(patch_script_path, "r") as f:
        content = f.read()

    content = re.sub(
        r"^export CROWDSTRIKE_TAGS=.*$",
        "export CROWDSTRIKE_TAGS=Flex_Guadalajara_PROD",
        content,
        flags=re.MULTILINE
    )

    content = re.sub(
        r"^\s*\./scripts/prepare-dvc\.sh",
        "#./scripts/prepare-dvc.sh",
        content,
        flags=re.MULTILINE
    )

    with open(patch_script_path, "w") as f:
        f.write(content)
    
    print("[✓] Modificaciones aplicadas a setup-patch.sh.")

    print("[*] Añadiendo llave GPG mediante apt-key...")
    apt_key_cmd = "sudo apt-key adv --keyserver hkp://keyserver.ubuntu.com:80 --recv-keys 32EE5355A6BC6E42"
    run_interactive(apt_key_cmd)

    mark_step_completed("flex_tag")

def run_security_patch():
    if is_step_completed("run_security_patch"):
        print("[=] Paso 'run_security_patch' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO 5: Ejecución de setup-patch.sh ---")
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    user_home = f"/home/{sudo_user}"
    sec_dir = os.path.join(user_home, "security-hardened-image")
    patch_script = os.path.join(sec_dir, "scripts/setup-patch.sh")

    if not os.path.exists(patch_script):
        raise FileNotFoundError(f"No se encontró el script en: {patch_script}")

    run_command(f"chmod +x {patch_script}")
    run_interactive(f"sudo chown -R {sudo_user}:{sudo_user} {sec_dir}")

    cmd = f"cd {sec_dir} && ./scripts/setup-patch.sh"
    run_interactive(cmd, timeout=3600)

    mark_step_completed("run_security_patch")

def validate_and_lego_setup():
    if is_step_completed("validate_and_lego_setup"):
        print("[=] Paso 'validate_and_lego_setup' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO 6: Validacion de Parches y Configuracion de Lego-Infra ---")
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    user_home = f"/home/{sudo_user}"
    sec_op_dir = os.path.join(user_home, "security-hardened-image/security_features_operation")

    print("[*] Ejecutando validacion de parches de seguridad...")
    val_cmd = f"cd {sec_op_dir} && python3 ./security_features_operator.py -c ansible.cfg -a validate"
    run_interactive(val_cmd, timeout=600)

    print("[*] Agregando repositorio universe e instala librerias pip de Google...")
    # -n: no corre su propio apt update; lo hacemos con apt_update() para
    # usar la logica default -> mirrors alternos.
    run_interactive("sudo add-apt-repository -n universe -y")
    apt_update()
    run_interactive("sudo pip3 install google-cloud-appengine-logging google-cloud-audit-log google-cloud-logging")

    lego_dir = os.path.join(user_home, "lego-infra")
    if not os.path.exists(lego_dir):
        print("[*] Clonando repo lego-infra...")
        clone_cmd = f"git clone https://mfg-partners.googlesource.com/lego-infra {lego_dir}"
        run_command(clone_cmd)
    else:
        print("[=] El repositorio 'lego-infra' ya existe. Omitiendo clonacion...")

    ansible_script_dir = os.path.join(lego_dir, "lego_setup/ansible_installation_script")
    print("[*] Ejecutando install-ansible-clean.sh...")
    ansible_cmd = f"cd {ansible_script_dir} && chmod +x install-ansible-clean.sh && ./install-ansible-clean.sh"
    run_interactive(ansible_cmd, timeout=1200)

    print("[*] Instalando librerias finales con pip3...")
    run_interactive("sudo pip3 install colorlog jsonpickle google.cloud")

    mark_step_completed("validate_and_lego_setup")

def setup_nomachine_yaml():
    if is_step_completed("setup_nomachine_yaml"):
        print("[=] Paso 'setup_nomachine_yaml' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO 7: Actualizacion de URL NoMachine en YAML ---")
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    yaml_path = f"/home/{sudo_user}/lego-infra/lego_setup/lego_abmx_test_server/install-nomachine.yaml"

    if not os.path.exists(yaml_path):
        raise FileNotFoundError(f"No se encontró el archivo: {yaml_path}")

    state = load_state()
    nomachine_url = state.get("config", {}).get("nomachine_url", DEFAULT_NOMACHINE_URL)

    print(f"[+] Usando URL de NoMachine: {nomachine_url}")

    with open(yaml_path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    updated = False
    pattern = r'deb:\s*["\']?\{\{\s*nomachine_deb\s*\}\}["\']?'

    target_idx = 98
    if target_idx < len(lines) and re.search(pattern, lines[target_idx]):
        lines[target_idx] = re.sub(pattern, f'deb: "{nomachine_url}"', lines[target_idx])
        updated = True
    else:
        for i, line in enumerate(lines):
            if re.search(pattern, line):
                lines[i] = re.sub(pattern, f'deb: "{nomachine_url}"', line)
                updated = True
                break

    if not updated:
        raise RuntimeError("No se encontro el patron 'deb: \"{{ nomachine_deb }}\"' en install-nomachine.yaml")

    with open(yaml_path, "w", encoding="utf-8") as f:
        f.writelines(lines)

    print(f"[✓] Archivo {yaml_path} actualizado exitosamente.")
    mark_step_completed("setup_nomachine_yaml", {"nomachine_url": nomachine_url})

# ==============================================================================
# APT: SIEMPRE PRIMERO CON LOS SOURCES DEFAULT; MIRRORS ALTERNOS SOLO SI FALLA
# ==============================================================================
# Mirrors ALTERNOS, en orden. Solo se usan si el comando de apt falla con los
# sources default del sistema (/etc/apt/sources.list tal como lo dejo la
# instalacion de Ubuntu). Un mirror que ya es parte de los default (por
# ejemplo us.archive.ubuntu.com en equipos instalados en EE.UU.) se salta,
# porque ya se probo. Si tu org tiene un mirror interno/propio, ponlo primero.
APT_CANDIDATE_MIRRORS = [
    "http://us.archive.ubuntu.com/ubuntu/",
    "http://archive.ubuntu.com/ubuntu/",
    "http://mirrors.edge.kernel.org/ubuntu/",
    "http://mirror.math.princeton.edu/pub/ubuntu/",
    "http://azure.archive.ubuntu.com/ubuntu/",
]

APT_SOURCES_FILE = "/etc/apt/sources.list"
# Copia del sources.list DEFAULT. Se crea la primera vez que hace falta
# cambiar a un mirror alterno (las versiones anteriores del script tambien
# la creaban), y sirve para volver siempre a los sources default.
APT_SOURCES_BACKUP = "/etc/apt/sources.list.bak-provisioning"

# apt-get sin preguntas: -q (salida limpia para el log), -y, dpkg conserva
# los archivos de configuracion existentes sin preguntar (si no, un
# dist-upgrade se puede quedar esperando una respuesta que nadie ve) y espera
# hasta 5 min si otro apt/unattended-upgrades tiene el lock, en vez de fallar
# (antes de llamar a apt, _wait_for_apt_lock ya espero con mensajes claros).
# ForceIPv4: el equipo no tiene ruta IPv6 y apt perdia tiempo (y a veces
# fallaba) intentando primero las direcciones IPv6 de dl.google.com.
APT_GET = (
    "sudo DEBIAN_FRONTEND=noninteractive apt-get -q -y "
    "-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold "
    "-o DPkg::Lock::Timeout=300 -o Acquire::ForceIPv4=true"
)

APT_LOCK_FILES = ("/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock",
                  "/var/lib/apt/lists/lock", "/var/cache/apt/archives/lock")
APT_BACKGROUND_UNITS = ("apt-daily.timer", "apt-daily-upgrade.timer",
                        "apt-daily.service", "apt-daily-upgrade.service")


def _apt_lock_holders():
    """[(pid, nombre)] de los procesos que tienen algun lock de apt/dpkg."""
    res = subprocess.run(["sudo", "-n", "fuser", *APT_LOCK_FILES],
                         capture_output=True, text=True)
    holders = []
    for pid in sorted(set(re.findall(r"\d+", res.stdout))):
        try:
            with open(f"/proc/{pid}/comm") as f:
                name = f.read().strip()
        except OSError:
            continue
        holders.append((pid, name))
    return holders


def _wait_for_apt_lock(max_wait=1800, report_every=30):
    """Si otro proceso (casi siempre unattended-upgrades, que arranca solo
    despues de prender el equipo) tiene el lock de apt, espera con un mensaje
    claro en vez de dejar a apt imprimiendo 'Waiting for cache lock' sin fin."""
    if not shutil.which("fuser"):
        return
    start = time.time()
    last_report = None
    while True:
        holders = _apt_lock_holders()
        if not holders:
            if last_report is not None:
                print(f"[✓] El lock de apt quedo libre (se espero {int(time.time() - start)}s).")
            return
        waited = int(time.time() - start)
        if waited >= max_wait:
            print(f"[!] El lock de apt sigue ocupado tras {waited}s; apt lo seguira esperando.")
            return
        if last_report is None or time.time() - last_report >= report_every:
            who = ", ".join(f"{name} (PID {pid})" for pid, name in holders)
            print(f"[*] Esperando a que {who} termine y libere el lock de apt/dpkg "
                  f"(llevamos {waited}s). Es normal despues de prender el equipo. "
                  f"NO presiones Ctrl+C: el script sigue solo en cuanto se libere.")
            last_report = time.time()
        time.sleep(5)


def pause_apt_background_jobs():
    """Detiene (solo hasta el siguiente reinicio, no se deshabilita nada) los
    timers de apt-daily / unattended-upgrades para que no tomen el lock de
    apt a mitad del provisioning. Si unattended-upgrades ya estaba corriendo,
    se le pide que pare de forma segura (termina el paquete actual y sale)."""
    print("[*] Pausando apt-daily / unattended-upgrades mientras corre el provisioning "
          "(vuelven solos al reiniciar)...")
    run_command(f"sudo systemctl stop --no-block {' '.join(APT_BACKGROUND_UNITS)}", check=False)
    _wait_for_apt_lock()

# URL de un repo de Ubuntu dentro de sources.list (con o sin '/' final y con
# hasta un segmento extra como /pub/ubuntu/). Excluye PPAs de Launchpad.
_UBUNTU_URL_RE = re.compile(
    r"https?://((?!ppa\.)[A-Za-z0-9.-]+)(?:/[A-Za-z0-9._-]+)?/ubuntu/?(?=\s)"
)
# Regex exacta con la que las versiones anteriores del script reescribian
# sources.list. Sirve para reconocer un sources.list que quedo apuntando a
# un mirror alterno desde una corrida anterior.
_LEGACY_UBUNTU_URL_RE = re.compile(r"https?://[a-zA-Z0-9.-]+/ubuntu/")

# Lineas de apt-get update que indican que un repo no se pudo descargar.
_APT_FETCH_FAIL_RE = re.compile(r"^\s*(?:Err:\d+|[WE]: Failed to fetch)\s+(\S+)", re.M)
# Errores de red/mirror (cambiar de mirror o reintentar si puede ayudar).
# Cualquier otro error (paquete inexistente, dependencias rotas, etc.) se
# reporta de inmediato, porque otro mirror no lo arregla.
_APT_NETWORK_ERR_RE = re.compile(
    r"Failed to fetch|Hash Sum mismatch|Temporary failure resolving|Could not resolve|"
    r"Could not connect|Connection failed|Unable to connect|Connection timed out|"
    r"Undetermined Error|403\s+Forbidden|Could not get lock|Unable to acquire the dpkg",
    re.I,
)


class AptNonNetworkError(RuntimeError):
    """Fallo de apt que no es de red/mirror (no tiene caso probar mirrors)."""


def _url_host(url):
    return re.sub(r"^https?://", "", url).split("/", 1)[0]


def _ubuntu_hosts(sources_text):
    """Hosts de repos de Ubuntu usados en un sources.list (sin comentarios)."""
    hosts = set()
    for line in (sources_text or "").splitlines():
        if line.strip().startswith("#"):
            continue
        hosts.update(m.group(1) for m in _UBUNTU_URL_RE.finditer(line + " "))
    return hosts


def _read_text(path):
    try:
        with open(path, encoding="utf-8", errors="surrogateescape") as f:
            return f.read()
    except FileNotFoundError:
        return None
    except PermissionError:
        res = subprocess.run(["sudo", "-n", "cat", path], capture_output=True)
        return res.stdout.decode("utf-8", "surrogateescape") if res.returncode == 0 else None


def _sudo_write_file(path, text):
    _activate_sudo()
    res = subprocess.run(["sudo", "-n", "tee", path],
                         input=text.encode("utf-8", "surrogateescape"),
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if res.returncode != 0:
        raise RuntimeError(f"No se pudo escribir {path}: "
                           f"{res.stderr.decode('utf-8', 'replace').strip()}")


def _sources_pointing_to_mirror(sources_text, mirror_url):
    return _UBUNTU_URL_RE.sub(lambda _m: mirror_url, sources_text)


def _previous_mirror_rewrite(current, original):
    """Si 'current' es exactamente 'original' reescrito a uno de los mirrors
    alternos (por esta version del script o por una anterior), devuelve ese
    mirror. Si no, None."""
    if current == original:
        return None
    for mirror_url in APT_CANDIDATE_MIRRORS:
        for rx in (_UBUNTU_URL_RE, _LEGACY_UBUNTU_URL_RE):
            if rx.sub(lambda _m, m=mirror_url: m, original) == current:
                return mirror_url
    return None


def restore_default_apt_sources():
    """Deja /etc/apt/sources.list con los sources DEFAULT y devuelve su texto.

    Las versiones anteriores del script (y el fallback de esta misma version)
    dejaban sources.list apuntando a un mirror alterno, asi que las
    siguientes llamadas a apt iban a ese mirror primero. Si sources.list es
    exactamente el default reescrito a uno de los mirrors, se restaura el
    default desde APT_SOURCES_BACKUP. Si cambio por otra razon (por ejemplo
    'add-apt-repository'), ese cambio se respeta y pasa a ser el default.
    """
    current = _read_text(APT_SOURCES_FILE)
    if current is None:
        return None
    original = _read_text(APT_SOURCES_BACKUP)
    if original is None or original == current:
        return current

    mirror_url = _previous_mirror_rewrite(current, original)
    if mirror_url:
        print(f"[*] sources.list seguia apuntando al mirror alterno {mirror_url} "
              f"(lo dejo una corrida anterior). Restaurando los sources default...")
        _sudo_write_file(APT_SOURCES_FILE, original)
        return original

    mirror_hosts = {_url_host(m) for m in APT_CANDIDATE_MIRRORS}
    introduced = (_ubuntu_hosts(current) - _ubuntu_hosts(original)) & mirror_hosts
    if introduced:
        print(f"[!] sources.list usa {', '.join(sorted(introduced))}, que no esta en el "
              f"respaldo de los sources default ({APT_SOURCES_BACKUP}), y ademas tiene "
              f"otros cambios. No se toca; revisalo a mano si no es lo que quieres.")
        return current

    # Cambio legitimo (no es un mirror nuestro): pasa a ser el nuevo default.
    _sudo_write_file(APT_SOURCES_BACKUP, current)
    return current


def _run_live(cmd, tail_lines=40):
    """Corre 'cmd' mostrando su salida EN VIVO (terminal + log), sin leer
    nada del teclado. Devuelve (returncode, salida). Con tail_lines=None
    devuelve toda la salida; si no, solo las ultimas 'tail_lines' lineas."""
    proc = subprocess.Popen(cmd, shell=True, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", bufsize=1)
    lines = collections.deque(maxlen=tail_lines)
    for line in proc.stdout:
        line = line.rstrip("\n")
        print(f"    {line}")
        lines.append(line)
    return proc.wait(), "\n".join(lines)


# 'sudo apt --fix-broken install' sin preguntas (mismas opciones que APT_GET).
APT_FIX_BROKEN = (
    "sudo DEBIAN_FRONTEND=noninteractive apt --fix-broken install -q -y "
    "-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold "
    "-o DPkg::Lock::Timeout=300 -o Acquire::ForceIPv4=true"
)

# Salida de apt cuando hay paquetes rotos / dependencias sin cumplir.
_APT_BROKEN_RE = re.compile(
    r"--fix-broken install|Unmet dependencies|have unmet dependencies|"
    r"you have held broken packages", re.I)


def _apt_fix_broken():
    """Corre 'sudo apt --fix-broken install' sin preguntas. Devuelve rc."""
    print("[!] apt reporta dependencias sin cumplir / paquetes rotos. "
          "Reparando con 'sudo apt --fix-broken install'...")
    _activate_sudo()
    _wait_for_apt_lock()
    rc, _ = _run_live(APT_FIX_BROKEN)
    if rc == 0:
        print("[✓] 'apt --fix-broken install' completado.")
    else:
        print(f"[!] 'apt --fix-broken install' fallo (rc={rc}). Se reintenta el comando igual.")
    return rc


def _run_apt_cmd(cmd):
    """Corre un comando de apt con salida en vivo. Si dpkg quedo a medias
    (por ejemplo por un Ctrl+C durante una instalacion anterior), lo repara
    con 'dpkg --configure -a' y vuelve a correr el comando una vez. Si apt
    reporta dependencias sin cumplir (p.ej. update-manager-core pide un
    ubuntu-advantage-tools mas nuevo), corre 'sudo apt --fix-broken install'
    y vuelve a correr el comando una vez."""
    _wait_for_apt_lock()
    rc, tail = _run_live(cmd)
    if rc != 0 and "dpkg was interrupted" in tail:
        print("[!] dpkg quedo interrumpido en una corrida anterior. "
              "Reparando con 'dpkg --configure -a'...")
        _activate_sudo()
        _run_live("sudo DEBIAN_FRONTEND=noninteractive dpkg --configure -a "
                  "--force-confdef --force-confold")
        rc, tail = _run_live(cmd)
    if rc != 0 and _APT_BROKEN_RE.search(tail):
        _apt_fix_broken()
        _wait_for_apt_lock()
        rc, tail = _run_live(cmd)
    return rc, tail


def _apt_update_result(rc, output, ubuntu_hosts):
    """'ok', 'network' (fallo algun repo de Ubuntu: reintentar o cambiar de
    mirror) o 'other' (error que otro mirror no arregla). Los avisos de
    repos que no son de Ubuntu (p.ej. una llave vencida de Google) no
    cuentan como fallo si apt-get termino bien."""
    failed_hosts = {_url_host(url) for url in _APT_FETCH_FAIL_RE.findall(output)}
    if failed_hosts & set(ubuntu_hosts):
        return "network"
    if rc == 0:
        return "ok"
    return "network" if _APT_NETWORK_ERR_RE.search(output) and not failed_hosts else "other"


def _run_apt_attempts(apt_command, description, label, max_retries, base_delay, ubuntu_hosts):
    """Corre 'apt-get update' y luego 'apt_command' (si no es None) con los
    sources tal como esten, hasta 'max_retries' veces con backoff. Devuelve
    True si todo salio bien, False si fallo por red/mirror. Lanza
    AptNonNetworkError si el fallo no es de red (otro mirror no lo arregla)."""
    for attempt in range(1, max_retries + 1):
        _activate_sudo()
        _wait_for_apt_lock()
        print(f"[*] apt-get update ({label}, intento {attempt}/{max_retries})...")
        rc, out = _run_live(f"{APT_GET} update", tail_lines=None)
        result = _apt_update_result(rc, out, ubuntu_hosts)
        if result == "other":
            raise AptNonNetworkError(
                f"'apt-get update' fallo (rc={rc}) por un problema que no es de red ni de "
                f"mirror (revisa los repos/llaves en el log de arriba).")
        if result == "network":
            print(f"[!] 'apt-get update' no pudo descargar los repos de Ubuntu ({label}).")
        elif apt_command is None:
            print(f"[✓] 'apt-get update' completado correctamente ({label}).")
            return True
        else:
            print(f"[*] {description} ({label}, intento {attempt}/{max_retries})...")
            rc, tail = _run_apt_cmd(apt_command)
            if rc == 0:
                print(f"[✓] '{description}' completado correctamente ({label}).")
                return True
            if not _APT_NETWORK_ERR_RE.search(tail):
                raise AptNonNetworkError(
                    f"'{description}' fallo (rc={rc}) por un problema que no es de red ni de "
                    f"mirror; cambiar de mirror no lo arregla. Ultimas lineas:\n{tail[-1500:]}")
            print(f"[!] '{description}' fallo por red ({label}, rc={rc}).")

        if attempt < max_retries:
            delay = base_delay * (2 ** (attempt - 1))
            print(f"[*] Reintentando en {delay}s ({label})...")
            time.sleep(delay)
    return False


def _probe_mirror(mirror_url, connect_timeout=15):
    """HEAD request rapido para saber si el mirror responde antes de
    perder tiempo reescribiendo sources.list y corriendo apt."""
    probe = subprocess.run(
        ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
         "--max-time", str(connect_timeout), mirror_url],
        capture_output=True, text=True
    )
    http_code = probe.stdout.strip()
    return probe.returncode == 0 and http_code.startswith(("2", "3")), http_code


def _apt_with_mirror_fallback(apt_command, description, max_retries_per_mirror=2,
                               base_delay=10, connect_timeout=15, max_retries_default=2):
    """Nucleo de TODAS las llamadas a apt que descargan algo (apt_update,
    apt_install y el dist-upgrade previo a Ansible).

    Fase 1 (default): restaura los sources default si una corrida anterior
    los dejo en un mirror, y corre 'apt-get update' + 'apt_command' SIN
    tocar sources.list. Si funciona, termina aqui.

    Fase 2 (fallback): solo si la fase 1 fallo por red. Prueba uno por uno
    los mirrors de APT_CANDIDATE_MIRRORS (reescribiendo sources.list a partir
    de los default). El primero que funcione se queda en sources.list para
    lo que sigue (Ansible incluido) hasta la siguiente llamada a apt, que
    vuelve a empezar por los default.

    Devuelve "default" o el mirror que funciono. Lanza RuntimeError si todo
    falla (y deja los sources default).
    """
    default_text = restore_default_apt_sources()
    default_hosts = _ubuntu_hosts(default_text)
    print(f"[*] '{description}': usando los sources default del sistema "
          f"({', '.join(sorted(default_hosts)) or 'sin repos de Ubuntu en sources.list'})...")
    if _run_apt_attempts(apt_command, description, "sources default",
                         max_retries_default, base_delay, default_hosts):
        return "default"

    if not default_hosts:
        raise RuntimeError(f"'{description}' fallo y {APT_SOURCES_FILE} no tiene repos de "
                           f"Ubuntu que se puedan cambiar a un mirror alterno.")

    print(f"[!] '{description}' fallo con los sources default. Probando mirrors alternos...")
    if _read_text(APT_SOURCES_BACKUP) is None:
        _sudo_write_file(APT_SOURCES_BACKUP, default_text)

    try:
        for mirror_url in APT_CANDIDATE_MIRRORS:
            host = _url_host(mirror_url)
            if host in default_hosts:
                print(f"[=] {mirror_url} ya es parte de los sources default (ya se probo). Siguiente...")
                continue
            print(f"[*] Probando mirror alterno: {mirror_url}")
            reachable, http_code = _probe_mirror(mirror_url, connect_timeout)
            if not reachable:
                print(f"[!] El mirror no respondio (HTTP '{http_code}'). Probando el siguiente...")
                continue

            _sudo_write_file(APT_SOURCES_FILE, _sources_pointing_to_mirror(default_text, mirror_url))
            if _run_apt_attempts(apt_command, description, f"mirror={mirror_url}",
                                 max_retries_per_mirror, base_delay, {host}):
                print(f"[*] sources.list queda en {mirror_url} hasta la siguiente llamada a apt "
                      f"(que vuelve a intentar primero con los default).")
                return mirror_url
            print(f"[!] {mirror_url} agoto sus reintentos para '{description}'. Probando el siguiente...")
    except BaseException:
        _sudo_write_file(APT_SOURCES_FILE, default_text)
        raise

    _sudo_write_file(APT_SOURCES_FILE, default_text)
    raise RuntimeError(
        f"No se pudo completar '{description}' ni con los sources default ni con "
        f"los mirrors alternos ({', '.join(APT_CANDIDATE_MIRRORS)}). Se dejaron los "
        f"sources default. Verifica la red del equipo o agrega un mirror interno "
        f"confiable al inicio de APT_CANDIDATE_MIRRORS."
    )


def apt_update():
    """'apt-get update': primero con los sources default y, solo si falla,
    con mirrors alternos. Usar SIEMPRE en vez de 'sudo apt update' suelto."""
    return _apt_with_mirror_fallback(None, "apt-get update")


def apt_install(pkgs, update=True):
    """Instala uno o mas paquetes ('git curl' o ['git', 'curl']): primero
    con los sources default y, solo si falla por red, con mirrors alternos.
    Usar SIEMPRE en vez de 'sudo apt install -y ...' suelto.

    Con update=True (default) corre 'apt-get update' antes de instalar
    (necesario, por ejemplo, justo despues de agregar un repo nuevo).
    """
    pkgs_str = pkgs if isinstance(pkgs, str) else " ".join(pkgs)
    install_cmd = f"{APT_GET} install {pkgs_str}"
    description = f"apt-get install {pkgs_str}"

    if update:
        return _apt_with_mirror_fallback(install_cmd, description)

    # Sin update previo: install directo con lo que ya este configurado. Si
    # falla por red, pasa al flujo completo (update + install, default y
    # luego mirrors alternos).
    _activate_sudo()
    print(f"[*] {description} (sin update previo)...")
    rc, tail = _run_apt_cmd(install_cmd)
    if rc == 0:
        print(f"[✓] {description} completado.")
        return "default"
    if not _APT_NETWORK_ERR_RE.search(tail):
        raise AptNonNetworkError(f"'{description}' fallo (rc={rc}). Ultimas lineas:\n{tail[-1500:]}")
    print(f"[!] '{description}' fallo por red sin update previo. Reintentando con update...")
    return _apt_with_mirror_fallback(install_cmd, description)


def apt_local(args, description=None):
    """apt-get que NO descarga nada (purge, autoremove, clean): sin
    preguntas, con salida en vivo y esperando el lock si esta ocupado."""
    description = description or f"apt-get {args}"
    _activate_sudo()
    print(f"[*] {description}...")
    rc, tail = _run_apt_cmd(f"{APT_GET} {args}")
    if rc != 0:
        raise RuntimeError(f"'{description}' fallo (rc={rc}). Ultimas lineas:\n{tail[-1500:]}")


def ensure_apt_mirror_ready(max_retries_per_mirror=2, base_delay=10, connect_timeout=15):
    """Pre-flight ANTES de correr el playbook de Ansible.

    El playbook incluye un 'apt-get dist-upgrade' con un solo intento; si el
    repo de Ubuntu falla en ese momento (403, connection reset), se cae todo
    el Paso 8. Por eso el dist-upgrade se corre aqui primero: con los
    sources default y, solo si fallan, con mirrors alternos (ver
    _apt_with_mirror_fallback). Cuando Ansible llega a su dist-upgrade ya no
    queda nada (o casi nada) por descargar.
    """
    prepare_snapd_for_upgrade()

    def _dist_upgrade():
        _apt_with_mirror_fallback(
            f"{APT_GET} dist-upgrade",
            "apt-get dist-upgrade",
            max_retries_per_mirror=max_retries_per_mirror,
            base_delay=base_delay,
            connect_timeout=connect_timeout,
        )

    try:
        _dist_upgrade()
    except AptNonNetworkError as e:
        if not _SNAP_HOOK_FAIL_RE.search(str(e)):
            raise
        # Plan B: aun con snapd actualizado, el snap de Firefox no se pudo
        # instalar. Se congela el paquete de transicion 'firefox' (el .deb que
        # solo instala el snap) para que ni este dist-upgrade ni el de Ansible
        # lo intenten, y se sigue con el resto de los paquetes.
        print_ascii_fail("El snap de Firefox fallo al instalarse durante el dist-upgrade.")
        print("[*] Congelando 'firefox' (apt-mark hold) y reintentando el dist-upgrade sin el...")
        run_command("sudo apt-mark hold firefox", check=False)
        _activate_sudo()
        _run_live("sudo DEBIAN_FRONTEND=noninteractive dpkg --configure -a "
                  "--force-confdef --force-confold")
        _dist_upgrade()
        print("[!] dist-upgrade completado SIN Firefox (queda en hold). Para instalarlo "
              "despues: 'sudo apt-mark unhold firefox && sudo apt-get install firefox'.")
    return True


# Errores de hooks de snap durante el preinst del .deb de transicion de
# Firefox (Ubuntu 22.04 instala Firefox como snap).
_SNAP_HOOK_FAIL_RE = re.compile(
    r'run hook "\w+"|snap "firefox"|firefox_.*\.deb', re.I)


def prepare_snapd_for_upgrade():
    """Actualiza snapd y apparmor ANTES del dist-upgrade.

    En el dist-upgrade, el .deb de 'firefox' (que solo instala el snap) se
    desempaca antes que snapd y apparmor. Con el snapd viejo de la imagen, el
    snap nuevo de Firefox (y mesa-2604) no se entiende ('unknown interface',
    'no slot named gpu-2604') y sus hooks fallan con 'mkdir: Permission
    denied', lo que tumba todo el dist-upgrade. Con snapd al dia, no pasa."""
    print("[*] Actualizando snapd y apparmor antes del dist-upgrade "
          "(lo necesita el snap de Firefox)...")
    try:
        apt_install("--only-upgrade snapd apparmor")
    except Exception as e:
        print(f"[!] Advertencia: no se pudo actualizar snapd/apparmor ({e}). Se sigue igual.")
        return
    run_command("sudo systemctl reload apparmor", check=False)
    run_command("sudo systemctl restart snapd.service", check=False)
    # El snap 'snapd' (si existe) trae una version aun mas nueva y tiene
    # prioridad sobre la del .deb.
    installed = subprocess.run(["snap", "list", "snapd"], capture_output=True, text=True)
    if installed.returncode == 0:
        run_command("sudo snap refresh snapd", check=False)
    version = subprocess.run(["snap", "version"], capture_output=True, text=True).stdout
    for line in version.splitlines():
        if line.startswith(("snap ", "snapd ")):
            print(f"    {line}")


DHCP_SOURCE_HOST = "172.24.125.136"
DHCP_SERVICES = ("isc-dhcp-server", "isc-dhcp-server6")


def _ensure_isc_dhcp_server_installed():
    """isc-dhcp-server normalmente lo instala el playbook de Ansible. Si el
    paso de DHCP corre antes (equipo nuevo), se instala aqui para que
    'systemctl restart' no falle con 'Unit isc-dhcp-server.service not
    found'. Ansible despues solo confirma que ya esta instalado."""
    version = _installed_pkg_version("isc-dhcp-server")
    if version:
        print(f"[=] isc-dhcp-server ya esta instalado ({version}).")
        return
    print("[*] isc-dhcp-server todavia no esta instalado. Instalandolo...")
    apt_install(["isc-dhcp-server"])


def _restart_dhcp_services(fatal=True):
    """Reinicia isc-dhcp-server e isc-dhcp-server6. Si alguno falla, muestra
    las ultimas lineas de su log para ver la causa. Con fatal=False solo
    avisa y devuelve False en vez de detener el programa."""
    all_ok = True
    for svc in DHCP_SERVICES:
        _activate_sudo()
        print(f"[CMD] sudo systemctl restart {svc}")
        res = subprocess.run(["sudo", "systemctl", "restart", svc],
                             stdin=subprocess.DEVNULL, capture_output=True, text=True)
        if res.returncode == 0:
            print(f"[✓] {svc} reiniciado.")
            continue
        all_ok = False
        journal = subprocess.run(["sudo", "journalctl", "-u", svc, "-n", "25", "--no-pager"],
                                 stdin=subprocess.DEVNULL, capture_output=True, text=True).stdout
        print(f"[!] No se pudo reiniciar {svc} (rc={res.returncode}): {res.stderr.strip()}")
        print(f"[!] Ultimas lineas del log de {svc}:\n{journal.rstrip()}")
        if fatal:
            print_ascii_fail(f"No se pudo reiniciar {svc}.")
            raise RuntimeError(
                f"'systemctl restart {svc}' fallo (rc={res.returncode}). Revisa /etc/dhcp/ "
                f"y el log del servicio de arriba."
            )
    return all_ok


def _setup_dhcp_from_source_rack(fatal_restart=True):
    """Instala isc-dhcp-server si falta, baja dhcpd.conf y dhcpd6.conf del
    rack fuente (DHCP_SOURCE_HOST), los pone en /etc/dhcp/ y reinicia los
    servicios. Devuelve True si los servicios quedaron reiniciados."""
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    home_dir = f"/home/{sudo_user}"

    _ensure_isc_dhcp_server_installed()

    _scp_download("testusr", DHCP_SOURCE_HOST, "/etc/dhcp/dhcpd.conf", home_dir)
    _scp_download("testusr", DHCP_SOURCE_HOST, "/etc/dhcp/dhcpd6.conf", home_dir)
    for name in ("dhcpd.conf", "dhcpd6.conf"):
        run_command(f"sudo mv {home_dir}/{name} /etc/dhcp/{name}")

    return _restart_dhcp_services(fatal=fatal_restart)


def ensure_dhcp():
    """DHCP ANTES de Ansible (equipo nuevo incluido): instala isc-dhcp-server
    si falta, baja dhcpd.conf/dhcpd6.conf del rack fuente y reinicia los
    servicios.

    Si aqui los servicios no arrancan (por ejemplo porque la red de prueba
    todavia no esta configurada), solo se avisa y se sigue: el paso
    provisional_dhcp(), despues de Ansible, los vuelve a configurar y
    reiniciar, y ahi un fallo si detiene el programa."""
    if is_step_completed("ensure_dhcp"):
        print("[=] Paso 'ensure_dhcp' ya fue ejecutado previamente. Omitiendo...")
        return
    print("--- PASO: Asegurar configuracion de DHCP (antes de Ansible) ---")

    if _setup_dhcp_from_source_rack(fatal_restart=False):
        print("[✓] DHCP configurado y servicios reiniciados.")
        mark_step_completed("ensure_dhcp")
    else:
        print("[!] Los servicios DHCP no arrancaron todavia. Se continua; se vuelven a "
              "configurar y reiniciar en el Paso 9, despues de Ansible.")

def run_ansible_playbook():
    if is_step_completed("run_ansible_playbook"):
        print("[=] Paso 'run_ansible_playbook' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO 8: Ejecucion de Ansible Playbook ---")
    state = load_state()
    hostname = state.get("config", {}).get("hostname")

    if not hostname:
        raise RuntimeError("No se encontro el hostname en la configuracion. Asegurate de correr 'set_ID' primero.")

    print("[*] Pre-flight antes de Ansible: apt-get dist-upgrade (con los sources default; "
          "mirrors alternos solo si fallan). Puede tardar 20-30 min; la parte de "
          "'Installing the firefox snap' se ve congelada varios minutos y es normal. "
          "NO presiones Ctrl+C mientras se instalan paquetes.")
    ensure_apt_mirror_ready()

    pip_upgrade_cmd = 'sudo python3.10 -m pip install --upgrade pip'
    downgrade_cmd = 'sudo python3.10 -m pip install "setuptools<70.0.0"'

    print("[*] Actualizando pip a la ultima version...")
    run_interactive(pip_upgrade_cmd)

    print("[*] Aplicando downgrade de setuptools PRE-Ansible...")
    run_interactive(downgrade_cmd)

    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    playbook_dir = f"/home/{sudo_user}/lego-infra/lego_setup/lego_abmx_test_server"

    cmd = (
        f"cd {playbook_dir} && "
        f"ansible-playbook -i localhost, lego_abmx_test_server_setup.yml -vv "
        f"--ask-become-pass --connection=local --vault-id @prompt --flush-cache"
    )

    print(f"[CMD Interactive] {cmd}")
    child = _spawn_bash(cmd, encoding="utf-8", timeout=None)
    
    output_buffer = ""

    class PexpectLogger:
        def write(self, text):
            nonlocal output_buffer
            sys.stdout.write(text)
            sys.stdout.flush()
            output_buffer += text

        def flush(self):
            sys.stdout.flush()

    child.logfile_read = PexpectLogger()

    while True:
        idx = child.expect([
            r"BECOME password:",
            r"Vault password \(default\):",
            r"Do you want to continue\?",
            r"Was lego bootstrap script",
            r"Enter Test Network Interface",
            r"Enter VPN Network Interface",
            r"Enter SFC Network Interface",
            r"Enter Tross Network Interface",
            r"Are the values correct\?",
            r"do you want to replace it\?",
            r"Enter computer name",
            r"Press Enter to exit and view the task timing summary",
            pexpect.EOF
        ], timeout=None)

        if idx == 0:
            child.sendline(SUDO_PASSWORD)
        elif idx == 1:
            child.sendline(VAULT_PASSWORD)
        elif idx in (2, 3):
            child.sendline("yes")
        elif idx == 4:
            child.sendline("ens4f0")
        elif idx in (5, 6, 7):
            child.sendline("none")
        elif idx in (8, 9):
            child.sendline("yes")
        elif idx == 10:
            print(f"\n[*] Enviando hostname configurado: {hostname}")
            child.sendline(hostname)
        elif idx == 11:
            print("\n[*] Detectado prompt de salida (task timing). Enviando ENTER...")
            child.sendline("")
        elif idx == 12:
            break

    child.close()

    print("[*] Reactivando sudo de forma automatica tras el comando de ansible...")
    _activate_sudo()

    failed_match = re.search(r"failed=(\d+)", output_buffer)
    if failed_match:
        failed_count = int(failed_match.group(1))
        if failed_count > 0:
            print_ascii_fail(f"Ansible reporto {failed_count} tarea(s) fallida(s) (failed > 0).")
            raise RuntimeError(f"Ansible Playbook finalizo con {failed_count} tarea(s) fallida(s).")

    if child.exitstatus != 0:
        print_ascii_fail("Error en ejecucion de ansible-playbook.")
        raise RuntimeError(f"Error en ejecucion de ansible-playbook (Exit code: {child.exitstatus})")

    print_ascii_pass()

    print("[*] Aplicando downgrade de setuptools POST-Ansible...")
    run_interactive(downgrade_cmd)
    
    mark_step_completed("run_ansible_playbook")
    print("[*] Esperando 15 segundos antes de finalizar el paso...")
    time.sleep(15)

def provisional_dhcp():
    """Paso 9 (despues de Ansible): instala isc-dhcp-server si falta, baja
    dhcpd.conf y dhcpd6.conf desde el rack fuente, los pone en /etc/dhcp/ y
    reinicia los servicios DHCP (IPv4 e IPv6). Aqui un fallo detiene el
    programa."""
    if is_step_completed("provisional_dhcp"):
        print("[=] Paso 'provisional_dhcp' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO 9: Configuracion de Archivos DHCP ---")
    _setup_dhcp_from_source_rack(fatal_restart=True)

    print("[✓] Archivos DHCP instalados en /etc/dhcp/ y servicios reiniciados.")
    print("[*] Esperando 15 segundos...")
    time.sleep(15)

    mark_step_completed("provisional_dhcp")

def reinstall_goss():
    """Limpia binarios/archivos previos de Goss y lo reinstala de forma
    automatizada via el script oficial de goss.rocks. Es un paso independiente
    del testplan (con su propio estado en el JSON) que corre justo antes de
    run_final_abmx_config()."""
    if is_step_completed("reinstall_goss"):
        print("[=] Paso 'reinstall_goss' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO 9.5: Limpieza y Reinstalacion de Goss ---")

    print("[*] Limpiando archivos goss anteriores...")
    run_command("rm -f goss*", check=False)

    print("[*] Instalando Goss de forma automatizada...")
    goss_install_cmd = "curl -fsSL https://goss.rocks/install | sudo sh"
    run_interactive(goss_install_cmd)

    print("[✓] Goss reinstalado exitosamente.")
    mark_step_completed("reinstall_goss")

# ==============================================================================
# GHOSTFISH-DVC DESDE OTRO RACK (antes de run_final_abmx_config)
# ==============================================================================
# El playbook del mirror (dvc-clone-repo.yaml) solo corre 'dvc pull -f' si
# ~/ghostfish-dvc NO existe (o con force_install). Ese pull baja ~95 GB del
# remote DVC y tarda mucho; si el repo ya esta completo en este rack, Ansible
# se lo salta. get_dvc() copia el repo de un rack vecino que ya lo tenga
# completo: primero IP-1, luego IP-2, ... hasta DVC_SOURCE_MAX_HOSTS racks.
#
# Validacion: en el rack ORIGEN se usa 'dvc status' (alli DVC esta instalado).
# En ESTE rack DVC todavia no existe antes del mirror (lo instala el playbook),
# asi que la copia se valida comparando numero de archivos y bytes contra el
# origen. Si ademas DVC ya esta instalado aqui, se corre 'dvc status' solo
# como aviso. Nada de esto aborta el script: si la copia no cuadra se borra y
# el mirror hace el 'dvc pull' normal.
DVC_REPO_NAME = "ghostfish-dvc"
DVC_SOURCE_MAX_HOSTS = 10
DVC_SOURCE_MIN_OCTET = 100          # rack 1 = .100 (ver set_ID)
DVC_SSH_OPTS = "-o ConnectTimeout=10 -o ServerAliveInterval=30 -o ServerAliveCountMax=6"
DVC_STATUS_TIMEOUT = 1800           # 'dvc status' puede tardar si recalcula hashes
DVC_COPY_TIMEOUT = 4 * 3600         # ~185 GB a 1 Gb/s son ~30 min; margen amplio
DVC_FREE_SPACE_MARGIN = 10 * 1024 ** 3


def _dvc_source_hosts():
    """IPs a probar en orden descendente: IP de este rack -1, -2, ...
    sin bajar de DVC_SOURCE_MIN_OCTET."""
    state = load_state()
    own_ip = state.get("config", {}).get("ip_address")
    if not own_ip:
        raise RuntimeError("No se encontro la IP en la configuracion. Asegurate de correr 'set_ID' primero.")
    prefix, own_last = own_ip.rsplit(".", 1)
    hosts = []
    for last in range(int(own_last) - 1, DVC_SOURCE_MIN_OCTET - 1, -1):
        hosts.append(f"{prefix}.{last}")
        if len(hosts) == DVC_SOURCE_MAX_HOSTS:
            break
    return hosts


def _ping_ok(ip, count=2, wait=2):
    res = subprocess.run(["ping", "-c", str(count), "-W", str(wait), ip],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return res.returncode == 0


def _pexpect_with_password(cmd, timeout, show_output=True):
    """Corre 'cmd' (ssh/scp) contestando la huella SSH y el password
    (SUDO_PASSWORD, misma convencion que _scp_download_once). Devuelve
    (exit_code, salida). 'timeout' es el tiempo TOTAL maximo del comando."""
    child = _spawn_bash(cmd, encoding="utf-8", timeout=None)
    if show_output:
        child.logfile_read = sys.stdout
    output = []
    deadline = time.time() + timeout
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            child.close(force=True)
            raise RuntimeError(f"Timeout ({timeout}s) en: {cmd}")
        idx = child.expect([
            r"Are you sure you want to continue connecting",
            r"[pP]assword:",
            pexpect.EOF,
            pexpect.TIMEOUT,
        ], timeout=min(remaining, 60))
        output.append(child.before or "")
        if idx == 0:
            child.sendline("yes")
        elif idx == 1:
            child.sendline(SUDO_PASSWORD)
        elif idx == 2:
            break
        # idx == 3: solo vuelve a revisar el deadline (scp largo sin prompts)
    child.close()
    return child.exitstatus, "".join(output)


def _dvc_ssh(host, remote_cmd, timeout=120):
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    cmd = f"ssh {DVC_SSH_OPTS} {sudo_user}@{host} {shlex.quote(remote_cmd)}"
    return _pexpect_with_password(cmd, timeout, show_output=False)


def _as_user_prefix(sudo_user):
    return f"sudo -u {sudo_user} " if _is_root() else ""


def _dvc_repo_check_cmd(repo):
    """Comando de shell que sale 0 solo si el repo DVC esta completo: tiene
    .git y .dvc/cache, y 'dvc status -q' dice que los datos del workspace
    coinciden con los .dvc (exit 0 = todo al dia)."""
    return (f"test -d {repo}/.git && test -d {repo}/.dvc/cache && "
            f"cd {repo} && python3 -m dvc status -q")


def _dvc_tree_stats_cmd(repo):
    """Imprime 'N_ARCHIVOS BYTES' del repo, sin .dvc/tmp (locks y base de
    estado de DVC, que cambian solos). -L sigue symlinks igual que 'scp -r',
    para que origen y copia se cuenten igual."""
    return (f"find -L {repo} -path {repo}/.dvc/tmp -prune -o -type f -printf '%s\\n' "
            f"| awk '{{n++; s+=$1}} END {{printf \"%d %d\\n\", n, s}}'")


def _parse_tree_stats(text):
    for line in reversed(text.strip().splitlines()):
        parts = line.split()
        if len(parts) == 2 and all(p.isdigit() for p in parts):
            return int(parts[0]), int(parts[1])
    return None


def _local_tree_stats(repo):
    res = subprocess.run(["bash", "-c", _dvc_tree_stats_cmd(repo)], stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True)
    return _parse_tree_stats(res.stdout)


def _local_dvc_installed():
    res = subprocess.run(["python3", "-c", "import dvc"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return res.returncode == 0


def _local_dvc_status_warn(dest, sudo_user):
    """Si DVC ya esta instalado en este rack, corre 'dvc status' y muestra la
    salida. Solo informativo: no decide nada."""
    if not _local_dvc_installed():
        print("[=] DVC aun no esta instalado en este rack (lo instala el mirror); "
              "se omite 'dvc status' local.")
        return
    cmd = _as_user_prefix(sudo_user) + "bash -c " + shlex.quote(f"cd {dest} && python3 -m dvc status")
    try:
        res = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, timeout=DVC_STATUS_TIMEOUT)
    except subprocess.TimeoutExpired:
        print("[!] 'dvc status' local tardo demasiado; se omite.")
        return
    tail = "\n".join(res.stdout.strip().splitlines()[-20:])
    if res.returncode == 0 and "up to date" in res.stdout:
        print("[✓] 'dvc status' local: todo al dia.")
    else:
        print(f"[!] 'dvc status' local (rc={res.returncode}) reporta diferencias (solo aviso):\n{tail}")


def _remote_dvc_info(host, sudo_user):
    """Valida en 'host' que ~/ghostfish-dvc exista y este completo.
    Devuelve (ok, (n_archivos, bytes), version, motivo)."""
    repo = f"/home/{sudo_user}/{DVC_REPO_NAME}"
    rc, _ = _dvc_ssh(host, f"test -d {repo}", timeout=60)
    if rc != 0:
        return False, None, None, f"no existe {repo} (o fallo ssh, rc={rc})"
    print(f"[*] {host}: validando que {DVC_REPO_NAME} este completo (dvc status)...")
    rc, _ = _dvc_ssh(host, _dvc_repo_check_cmd(repo), timeout=DVC_STATUS_TIMEOUT)
    if rc != 0:
        return False, None, None, f"'dvc status' reporta cambios o faltantes (rc={rc})"
    rc, out = _dvc_ssh(host, _dvc_tree_stats_cmd(repo), timeout=900)
    stats = _parse_tree_stats(out)
    if not stats or stats[0] == 0:
        return False, None, None, "no se pudo contar archivos/bytes"
    rc, out = _dvc_ssh(host, f"git -C {repo} describe --tags --always 2>/dev/null || echo desconocida",
                       timeout=60)
    lines = [l.strip() for l in out.splitlines() if l.strip()]
    version = lines[-1] if lines else "desconocida"
    return True, stats, version, None


def _fmt_stats(stats):
    return f"{stats[0]} archivos, {stats[1] / 1024**3:.1f} GB"


def _finish_dvc_copy(dest, sudo_user):
    """Ownership, locks viejos del rack origen y permisos del cache (la tarea de
    Ansible que hace este chmod solo corre si corre el dvc pull, que se salta)."""
    run_command(f"sudo chown -R {sudo_user}:{sudo_user} {dest}", check=False)
    for lock in ("tmp/lock", "tmp/rwlock", "cache/lock", "cache/rwlock"):
        lock_path = os.path.join(dest, ".dvc", lock)
        if os.path.exists(lock_path):
            os.remove(lock_path)
    cache = os.path.join(dest, ".dvc", "cache")
    run_command(f"sudo chmod -R 2777 {cache}", check=False)
    run_command(f"sudo setfacl -R -d -m g::rwx,o::rwx {cache} 2>/dev/null || true", check=False)
    run_command(f"sudo setfacl -R -m g::rwx,o::rwx {cache} 2>/dev/null || true", check=False)


def get_dvc():
    """Antes de run_final_abmx_config(): copia ~/ghostfish-dvc por scp desde
    el rack anterior (IP-1, luego IP-2, ...). Por cada candidato: valida ping,
    que exista la carpeta y que este completa ('dvc status' en el origen); si
    pasa, la descarga y compara archivos/bytes contra el origen. Asi el
    'dvc pull' del mirror se salta porque el repo ya existe. Nunca aborta: si
    ningun rack sirve, el mirror hace el dvc pull normal."""
    if is_step_completed("get_dvc"):
        print("[=] Paso 'get_dvc' ya fue ejecutado previamente. Omitiendo...")
        return

    print(f"--- PASO: Descarga de {DVC_REPO_NAME} desde otro rack ---")
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    user_home = f"/home/{sudo_user}"
    dest = os.path.join(user_home, DVC_REPO_NAME)
    tmp_dir = os.path.join(user_home, f".{DVC_REPO_NAME}.download")
    downloaded = os.path.join(tmp_dir, DVC_REPO_NAME)

    source = version = None
    errors = []
    hosts = _dvc_source_hosts()
    for host in hosts:
        print(f"[*] Probando {host}...")
        if not _ping_ok(host):
            errors.append(f"{host}: sin respuesta a ping")
            print(f"[!] {host} no responde a ping. Probando el siguiente rack...")
            continue
        try:
            ok, src_stats, version, reason = _remote_dvc_info(host, sudo_user)
        except RuntimeError as e:
            ok, reason = False, str(e)
        if not ok:
            errors.append(f"{host}: {reason}")
            print(f"[!] {host}: {reason}. Probando el siguiente rack...")
            continue
        print(f"[*] {host} tiene {DVC_REPO_NAME} completo ({_fmt_stats(src_stats)}, version {version}).")

        # Si ya hay una copia aqui (p.ej. de una corrida anterior que se corto
        # en la validacion), compararla con el origen antes de volver a bajar.
        if os.path.isdir(dest):
            local_stats = _local_tree_stats(dest)
            if local_stats == src_stats:
                print(f"[✓] {dest} ya existe y coincide con {host} ({_fmt_stats(local_stats)}). "
                      f"No hace falta copiarlo de nuevo.")
                source = host
                break
            print(f"[!] {dest} ya existe pero no coincide con {host} "
                  f"(local: {_fmt_stats(local_stats) if local_stats else 'sin datos'}). Se reemplaza.")
            shutil.rmtree(dest, ignore_errors=True)

        free = shutil.disk_usage(user_home).free
        needed = src_stats[1] + DVC_FREE_SPACE_MARGIN
        if free < needed:
            errors.append(f"{host}: espacio insuficiente ({free / 1024**3:.0f} GB libres, "
                          f"se necesitan {needed / 1024**3:.0f} GB)")
            print(f"[!] Espacio insuficiente en {user_home} para copiar {src_stats[1] / 1024**3:.0f} GB.")
            break

        print(f"[*] Descargando por scp desde {host} (puede tardar ~30 min a 1 Gb/s)...")
        shutil.rmtree(tmp_dir, ignore_errors=True)
        os.makedirs(tmp_dir)
        t0 = time.time()
        try:
            # -p conserva fechas y permisos (DVC/git no tienen que rehashear todo).
            rc, _ = _pexpect_with_password(
                f"scp -rp {DVC_SSH_OPTS} {sudo_user}@{host}:{DVC_REPO_NAME} {tmp_dir}",
                DVC_COPY_TIMEOUT)
        except RuntimeError as e:
            rc = str(e)
        if rc != 0 or not os.path.isdir(downloaded):
            errors.append(f"{host}: fallo el scp ({rc})")
            print(f"[!] Fallo la copia desde {host} ({rc}). Probando el siguiente rack...")
            shutil.rmtree(tmp_dir, ignore_errors=True)
            continue
        print(f"[*] Copia terminada en {(time.time() - t0) / 60:.1f} min. Comparando con el origen...")

        local_stats = _local_tree_stats(downloaded)
        if local_stats != src_stats:
            errors.append(f"{host}: la copia no coincide (origen {_fmt_stats(src_stats)}, "
                          f"copia {_fmt_stats(local_stats) if local_stats else 'sin datos'})")
            print(f"[!] La copia desde {host} no coincide con el origen. Se borra y se prueba el siguiente rack...")
            shutil.rmtree(tmp_dir, ignore_errors=True)
            continue

        os.rename(downloaded, dest)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        print(f"[✓] La copia coincide con el origen ({_fmt_stats(local_stats)}).")
        source = host
        break

    if not source:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        print(f"[!] No se pudo copiar {DVC_REPO_NAME} de ningun rack ({hosts[0] if hosts else '-'} "
              f"a {hosts[-1] if hosts else '-'}):\n  " + "\n  ".join(errors))
        print("[!] Se continua sin copia: el playbook del mirror hara el 'dvc pull' normal (lento).")
        # Un repo a medias haria que Ansible se salte el pull: mejor que no exista.
        if os.path.isdir(dest):
            shutil.rmtree(dest, ignore_errors=True)
        mark_step_completed("get_dvc", {"dvc_source_host": None})
        return

    _finish_dvc_copy(dest, sudo_user)
    _local_dvc_status_warn(dest, sudo_user)
    print(f"[✓] {dest} listo (copiado desde {source}, version {version}).")
    mark_step_completed("get_dvc", {"dvc_source_host": source, "dvc_version": version})


def ensure_python3_git():
    """Instala python3-git (GitPython) para el /usr/bin/python3 del sistema,
    que es el que usa repo_updater.py durante el playbook final."""
    check_cmd = "/usr/bin/python3 -c 'import git'"
    if subprocess.run(check_cmd, shell=True, stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL).returncode == 0:
        print("[=] GitPython (python3-git) ya esta instalado.")
        return
    print("[*] Instalando python3-git (GitPython) requerido por repo_updater.py...")
    apt_install("python3-git")
    if subprocess.run(check_cmd, shell=True, stdout=subprocess.DEVNULL,
                      stderr=subprocess.DEVNULL).returncode != 0:
        raise RuntimeError("python3-git se instalo pero '/usr/bin/python3 -c \"import git\"' sigue fallando.")
    print("[✓] GitPython disponible para /usr/bin/python3.")


def run_final_abmx_config():
    if is_step_completed("run_final_abmx_config"):
        print("[=] Paso 'run_final_abmx_config' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO 10: Run Final ABMX Server Configuration via Git-Mirror ---")
    state = load_state()
    ip_address = state.get("config", {}).get("ip_address")

    if not ip_address:
        raise RuntimeError("No se encontro la IP en la configuracion. Asegurate de correr 'set_ID' primero.")

    sudo_user = os.environ.get('SUDO_USER', 'testusr')

    print("[*] Corrigiendo ownership de /home/testusr/.local...")
    fix_local_dir_cmd = f"sudo chown -R {sudo_user}:{sudo_user} /home/{sudo_user}/.local"
    run_interactive(fix_local_dir_cmd)

    # El playbook (run-repo-updater-infra-only.yaml, tarea 'Update CM infra
    # repos') corre /usr/bin/python3 repo_updater.py en esta maquina, y ese
    # script hace 'import git'. Sin GitPython falla con ModuleNotFoundError
    # y el playbook termina con exit code 2.
    ensure_python3_git()

    mirror_ip = "172.24.125.2"

    ssh_copy_cmd = f"ssh-copy-id -i ~/.ssh/id_rsa.pub {sudo_user}@{ip_address}"
    cmd_remote_copy = f"ssh {sudo_user}@{mirror_ip} '{ssh_copy_cmd}'"
    print(f"[CMD Interactive] {cmd_remote_copy}")

    child_copy = _spawn_bash(cmd_remote_copy, encoding="utf-8", timeout=300)
    child_copy.logfile_read = sys.stdout

    while True:
        idx = child_copy.expect([
            r"Are you sure you want to continue connecting \(yes/no/\[fingerprint\]\)\?",
            r"testusr@172\.24\.125\.2's password:",
            r"[pP]assword:",
            pexpect.EOF,
            pexpect.TIMEOUT
        ], timeout=120)

        if idx == 0:
            child_copy.sendline("yes")
        elif idx in (1, 2):
            child_copy.sendline(MIRROR_PASSWORD)
        elif idx == 3:
            break
        elif idx == 4:
            child_copy.close()
            raise RuntimeError("Timeout intentando ssh-copy-id desde el Git-Mirror.")

    child_copy.close()

    ansible_cmd = (
        f"cd ~/amp-ansible && ansible-playbook -i {ip_address}, repo_updater/configure-fish-station.yaml "
        f"-vv --ask-become-pass --ask-pass --flush-cache --vault-id @prompt"
    )
    cmd_remote_ansible = f"ssh -t {sudo_user}@{mirror_ip} '{ansible_cmd}'"
    print(f"[CMD Interactive] {cmd_remote_ansible}")

    child_ansible = _spawn_bash(cmd_remote_ansible, encoding="utf-8", timeout=None)
    child_ansible.logfile_read = sys.stdout

    play_recap_detected = False

    while True:
        idx = child_ansible.expect([
            r"Are you sure you want to continue connecting \(yes/no/\[fingerprint\]\)\?",
            r"testusr@172\.24\.125\.2's password:",
            r"SSH password:",
            r"BECOME password\[defaults to SSH password\]:",
            r"BECOME password:",
            r"Vault password \(default\):",
            r"Please enter the password for 'testusr' \(operator\)",
            r"\[sudo\] password for testusr:",
            r"PLAY RECAP",
            pexpect.EOF
        ], timeout=None)

        if idx == 0:
            child_ansible.sendline("yes")
        elif idx == 1:
            child_ansible.sendline(MIRROR_PASSWORD)
        elif idx in (2, 3, 4, 6, 7):
            child_ansible.sendline(SUDO_PASSWORD)
        elif idx == 5:
            child_ansible.sendline(VAULT_PASSWORD)
        elif idx == 8:
            play_recap_detected = True
            child_ansible.sendline("exit")
        elif idx == 9:
            break

    child_ansible.close()

    print("[*] Reactivando sudo de forma automatica tras salir del mirror...")
    _activate_sudo()

    if not play_recap_detected or child_ansible.exitstatus != 0:
        print_ascii_fail()
        raise RuntimeError(f"Error en ejecucion de ansible-playbook via git-mirror (Exit code: {child_ansible.exitstatus})")

    mark_step_completed("run_final_abmx_config")
    print("[*] Esperando 15 segundos antes de finalizar el paso...")
    time.sleep(15)

def create_networkmanager_symlink():
    if is_step_completed("create_networkmanager_symlink"):
        print("[=] Paso 'create_networkmanager_symlink' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO 11: Create NetworkManager Symlink & Install Required Packages ---")
    target_dir = "/usr/lib/systemd/system"

    print(f"[*] Listando archivos *etwork* en {target_dir}:")
    run_command(f"ls -l {target_dir}/*etwork*", check=False)

    print("[*] Actualizando lista de paquetes e instalando libsss-sudo y gnome-control-center...")
    apt_install(["libsss-sudo", "gnome-control-center"])

    print("[*] Creando symlink para network-manager.service...")
    symlink_cmd = f"sudo ln -sf {target_dir}/NetworkManager.service {target_dir}/network-manager.service"
    run_interactive(symlink_cmd)

    print("[*] Recargando daemon de systemd...")
    run_interactive("sudo systemctl daemon-reload")

    mark_step_completed("create_networkmanager_symlink")

# El playbook (Setup Test Network) y el resto del script esperan las
# interfaces de prueba como ens4f0/ens4f1. En algunos racks el kernel las
# nombra ens4f0np0/ens4f1np1; netplan las renombra por MAC (runbook).
TEST_NIC_CANDIDATES = {
    "ens4f0": ("ens4f0", "ens4f0np0"),
    "ens4f1": ("ens4f1", "ens4f1np1"),
}


def _nic_mac(candidates):
    """(nombre, MAC) de la primera interfaz de 'candidates' que exista."""
    for name in candidates:
        path = f"/sys/class/net/{name}/address"
        try:
            with open(path) as f:
                return name, f.read().strip().lower()
        except OSError:
            continue
    return None, None


def _list_nics():
    try:
        return sorted(n for n in os.listdir("/sys/class/net") if n != "lo")
    except OSError:
        return []


def ensure_test_interface():
    """ANTES de Ansible: el play 'Setup Test Network' corre
    'nmcli dev show ens4f0' y falla con "Device 'ens4f0' not found" si la
    interfaz tiene otro nombre. Si existe como ens4f0np0, se aplica el
    netplan del runbook (network_plan) para renombrarla a ens4f0."""
    if os.path.exists("/sys/class/net/ens4f0"):
        print("[✓] La interfaz de prueba ens4f0 existe.")
        return

    actual, _ = _nic_mac(TEST_NIC_CANDIDATES["ens4f0"])
    if not actual:
        nics = ", ".join(_list_nics()) or "(ninguna)"
        print_ascii_fail("No existe la interfaz de prueba ens4f0 (ni ens4f0np0).")
        raise RuntimeError(
            f"No se encontro la interfaz de prueba ens4f0 ni ens4f0np0. Interfaces en este "
            f"equipo: {nics}. Revisa que la tarjeta de red de prueba este conectada y "
            f"detectada antes de correr Ansible."
        )

    print(f"[*] La interfaz de prueba se llama '{actual}', pero el playbook espera 'ens4f0'. "
          f"Renombrandola con netplan (como en el runbook)...")
    network_plan(force=True)

    for _ in range(15):
        if os.path.exists("/sys/class/net/ens4f0"):
            print("[✓] Interfaz renombrada a ens4f0.")
            return
        time.sleep(1)

    print_ascii_fail("Netplan quedo configurado; falta reiniciar para que aplique ens4f0.")
    raise RuntimeError(
        f"Netplan ya renombra '{actual}' a 'ens4f0', pero el cambio no se aplico en caliente. "
        f"Reinicia el equipo (sudo reboot) y vuelve a correr el script: continua desde aqui."
    )


def network_plan(force=False):
    if is_step_completed("network_plan") and not force:
        print("[=] Paso 'network_plan' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO 12: Configure Netplan for ens4f0 & ens4f1 ---")

    name_f0, mac_f0 = _nic_mac(TEST_NIC_CANDIDATES["ens4f0"])
    name_f1, mac_f1 = _nic_mac(TEST_NIC_CANDIDATES["ens4f1"])

    if not mac_f0 or not mac_f1:
        print_ascii_fail()
        raise RuntimeError(
            f"No se pudieron obtener las direcciones MAC (ens4f0: {mac_f0}, ens4f1: {mac_f1}). "
            f"Interfaces en este equipo: {', '.join(_list_nics()) or '(ninguna)'}."
        )

    print(f"[+] MAC ens4f0: {mac_f0}")
    print(f"[+] MAC ens4f1: {mac_f1}")

    state = load_state()
    if "interfaces" not in state:
        state["interfaces"] = {}

    state["interfaces"]["ens4f0"] = mac_f0
    state["interfaces"]["ens4f1"] = mac_f1
    save_state(state)

    netplan_content = f"""# Let NetworkManager manage all devices on this system
network:
  version: 2
  ethernets:
      ens4f0np0:
               dhcp4: no
               match:
                   macaddress: {mac_f0}
               set-name: ens4f0
      ens4f1np1:
               dhcp4: no
               match:
                   macaddress: {mac_f1}
               set-name: ens4f1
  renderer: NetworkManager
"""

    netplan_path = "/etc/netplan/01-network-manager-all.yaml"
    temp_netplan = "/tmp/01-network-manager-all.yaml"

    print(f"[*] Actualizando {netplan_path}...")
    with open(temp_netplan, "w") as f:
        f.write(netplan_content)

    run_interactive(f"sudo mv {temp_netplan} {netplan_path}")
    run_interactive(f"sudo chmod 600 {netplan_path}")

    print("[*] Aplicando Netplan...")
    run_interactive("sudo netplan try --timeout 5")
    run_interactive("sudo netplan apply")

    mark_step_completed("network_plan")

def force_test_network_selection():
    """Fuerza que la conexion 'Test Network' quede activa y priorizada en la interfaz ens4f0.

    A diferencia del resto de los pasos del script, este NO se omite aunque ya
    se haya ejecutado en una corrida anterior: cada vez que se abre
    gf_provisioning.py (posterior al run final de ABMX) hay que verificar que
    'Test Network' siga seleccionada, y volver a seleccionarla si no lo esta.
    Por eso no hay 'if is_step_completed(...): return' aqui; mark_step_completed()
    se sigue llamando al final solo para fines de registro/reporte."""

    print("--- PASO: Forzar seleccion de 'Test Network' en Ethernet (ens4f0) ---")

    interface = "ens4f0"
    target_conn = "Test Network"

    print(f"[*] Consultando perfiles de NetworkManager asociados a {interface}...")
    result = subprocess.run(
        ["nmcli", "-t", "-f", "NAME,DEVICE,UUID", "connection", "show"],
        capture_output=True, text=True
    )

    if result.returncode != 0:
        print_ascii_fail()
        raise RuntimeError(f"No se pudo consultar las conexiones de NetworkManager: {result.stderr.strip()}")

    profiles_on_iface = []
    for line in result.stdout.strip().splitlines():
        parts = line.split(":")
        if len(parts) < 3:
            continue
        name, device = parts[0], parts[1]
        if device == interface:
            profiles_on_iface.append(name)

    print(f"[+] Perfiles detectados en {interface}: {profiles_on_iface or 'ninguno activo actualmente'}")

    all_names = subprocess.run(
        ["nmcli", "-t", "-f", "NAME", "connection", "show"],
        capture_output=True, text=True
    ).stdout.splitlines()

    if target_conn not in all_names:
        print_ascii_fail()
        raise RuntimeError(
            f"El perfil '{target_conn}' no existe en NetworkManager. "
            f"Debe crearse antes de poder forzar su seleccion."
        )

    print(f"[*] Activando el perfil '{target_conn}' en {interface}...")
    run_interactive(f'sudo nmcli connection up id "{target_conn}" ifname {interface}')

    print(f"[*] Asignando autoconexion y prioridad alta a '{target_conn}'...")
    run_interactive(
        f'sudo nmcli connection modify "{target_conn}" '
        f'connection.autoconnect yes connection.autoconnect-priority 100'
    )

    print(f"[*] Despriorizando otros perfiles detectados en {interface}...")
    for name in profiles_on_iface:
        if name == target_conn:
            continue
        print(f"    [-] Despriorizando perfil '{name}'...")
        run_interactive(f'sudo nmcli connection modify "{name}" connection.autoconnect-priority -100')

    print(f"[*] Verificando que '{target_conn}' quedo como conexion activa en {interface}...")
    verify = subprocess.run(
        ["nmcli", "-t", "-f", "GENERAL.CONNECTION", "device", "show", interface],
        capture_output=True, text=True
    )
    active_conn = verify.stdout.strip().split(":", 1)[-1].strip() if verify.stdout else ""

    if active_conn != target_conn:
        print_ascii_fail()
        raise RuntimeError(
            f"La conexion activa en {interface} es '{active_conn}', se esperaba '{target_conn}'."
        )

    print(f"[✓] '{target_conn}' quedo forzada como conexion activa en {interface}.")
    mark_step_completed("force_test_network_selection")

def _print_yellow_banner(message):
    """Imprime un mensaje resaltado en amarillo, con borde, para instrucciones manuales."""
    YELLOW = "\033[93m\033[1m"
    RESET = "\033[0m"
    border = "=" * 80
    print(f"\n{YELLOW}{border}")
    print(f"[!] {message}")
    print(f"{border}{RESET}\n")

def _print_green_banner(message):
    """Imprime un mensaje resaltado en verde, con borde, para confirmar exito o estado."""
    GREEN = "\033[92m\033[1m"
    RESET = "\033[0m"
    border = "=" * 80
    print(f"\n{GREEN}{border}")
    print(f"[✓] {message}")
    print(f"{border}{RESET}\n")

def _try_minicom_connect(device, baud):
    """Intenta abrir una sesion minicom sobre 'device' a la velocidad 'baud'.
    Devuelve el objeto pexpect.spawn conectado si tuvo exito, o None si fallo."""
    cmd = f"sudo minicom -D {device} -b {baud}"
    print(f"[CMD Interactive] {cmd}")
    c = _spawn_bash(cmd, encoding="utf-8", timeout=30)
    c.logfile_read = sys.stdout

    idx = c.expect([
        r"\[sudo\] password for .*:?",
        r"[pP]assword:",
        r"Cannot open|No such file or directory|Device or resource busy|does not exist",
        r"Welcome to minicom|Press CTRL-A Z for help",
        pexpect.EOF,
        pexpect.TIMEOUT
    ], timeout=20)

    if idx in (0, 1):
        c.sendline(SUDO_PASSWORD)
        idx2 = c.expect([
            r"Cannot open|No such file or directory|Device or resource busy|does not exist",
            r"Welcome to minicom|Press CTRL-A Z for help",
            pexpect.EOF,
            pexpect.TIMEOUT
        ], timeout=20)
        if idx2 == 1:
            return c
        c.close(force=True)
        return None
    elif idx == 3:
        return c
    else:
        c.close(force=True)
        return None

def _wait_for_console_connection(banner_message, devices, baud):
    """Cicla mostrando 'banner_message' en amarillo hasta detectar el cable de
    consola conectado (dispositivo serial presente) y establecer una sesion
    minicom valida sobre alguno de los 'devices'. No retorna hasta lograrlo."""
    while True:
        available = [d for d in devices if os.path.exists(d)]

        if not available:
            _print_yellow_banner(banner_message)
            print("[*] Cable de consola no detectado aun. Reintentando en 3 segundos...")
            time.sleep(3)
            continue

        for device in available:
            child = _try_minicom_connect(device, baud)
            if child:
                print(f"[✓] Conexion via minicom establecida en {device}")
                return child, device

        print("[!] Se detecto el dispositivo pero no se pudo abrir minicom. Reintentando en 3 segundos...")
        time.sleep(3)

def _wait_for_console_connection_enter(banner_message, devices, baud):
    """Igual que '_wait_for_console_connection', pero en vez de sondear solo,
    exige que el usuario presione ENTER antes de cada intento de deteccion.
    Muestra 'banner_message', espera ENTER y valida el cable de consola; si
    no se detecta (o no se logra abrir minicom), vuelve a mostrar el banner
    y a esperar ENTER, repitiendo hasta lograr una conexion valida."""
    while True:
        _print_yellow_banner(banner_message)
        input("Conecte el cable de consola y presione ENTER para continuar...")

        available = [d for d in devices if os.path.exists(d)]

        if not available:
            print("[!] Cable de consola no detectado. Verifique la conexion e intente nuevamente.")
            continue

        for device in available:
            child = _try_minicom_connect(device, baud)
            if child:
                print(f"[✓] Conexion via minicom establecida en {device}")
                return child, device

        print("[!] Se detecto el dispositivo pero no se pudo abrir minicom. Intente nuevamente.")

def _minicom_exit(child):
    """Sale de una sesion minicom con Ctrl+A, X, confirmando el dialogo
    'Leave Minicom?' con ENTER (la opcion 'Yes' viene resaltada por defecto).
    Es seguro llamarla mas de una vez sobre el mismo 'child': si la sesion
    ya esta cerrada, no hace nada (evita el error 'Bad file descriptor')."""
    if child is None or getattr(child, "closed", False):
        return
    print("[*] Saliendo de minicom (Ctrl+A, X)...")
    try:
        child.send(chr(1))  # Ctrl+A
        time.sleep(0.5)
        child.send("x")
        idx = child.expect(
            [r"Leave Minicom\?", pexpect.TIMEOUT, pexpect.EOF],
            timeout=15
        )
        if idx == 0:
            child.sendline("")  # "Yes" viene resaltado por defecto, Enter confirma
    except Exception as e:
        print(f"[!] Advertencia: no se pudo confirmar la salida limpia de minicom ({e}).")
    finally:
        try:
            child.close(force=True)
        except Exception:
            pass
        # Cada vez que salimos de una consola minicom (ZPE, Juniper) se limpia
        # la terminal, para no dejar mezclado el output de la sesion serial
        # con lo que sigue imprimiendo el script.
        os.system("clear")

def _juniper_expect_or_fail(child, patterns, timeout, error_msg):
    """Helper para juniper_config(): hace expect() sobre 'patterns' y agrega
    pexpect.TIMEOUT y pexpect.EOF automaticamente como ultimas opciones.
    Si cae en TIMEOUT/EOF, imprime el banner de fallo y lanza RuntimeError.
    NO cierra minicom aqui: el 'finally' de juniper_config() se encarga de
    eso una sola vez, para evitar cierres duplicados sobre el mismo child."""
    full_patterns = list(patterns) + [pexpect.TIMEOUT, pexpect.EOF]
    idx = child.expect(full_patterns, timeout=timeout)
    if idx >= len(patterns):
        print_ascii_fail()
        raise RuntimeError(error_msg)
    return idx

JUNOS_EXPECTED_BANNER = "--- JUNOS 20.2R2.11 Kernel 64-bit FLEX"


def juniper_config():
    if is_step_completed("juniper_config"):
        print("[=] Paso 'juniper_config' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO: Configuracion Automatica del Juniper via Consola Serial ---")

    mensaje = (
        "Conecte cable consola al puerto CON del Juniper (Por la parte de atras) "
        "y el otro extremo a un puerto USB 3.0 del Superlogics/ABMX."
    )

    # --- PASO A: Exigir ENTER del usuario y validar el cable de consola antes de continuar ---
    child, used_device = _wait_for_console_connection_enter(mensaje, ["/dev/ttyUSB0", "/dev/ttyUSB1"], 9600)
    child.logfile_read = sys.stdout

    try:
        # Los patrones no se anclan al final de linea: minicom refresca su
        # barra de estado periodicamente, lo que rompe un anclaje estricto.

        # --- PASO B: Login ---
        print("[*] Buscando prompt de login del Juniper...")
        child.sendline("")
        idx = _juniper_expect_or_fail(
            child,
            [r"login:", r"root@.*[%>#]\s"],
            timeout=20,
            error_msg="No se detecto el prompt 'login:' del Juniper tras conectar por consola."
        )

        if idx != 0:
            # La sesion ya estaba autenticada: el banner de version solo se
            # imprime al hacer login, asi que se cierra la sesion (saliendo
            # del CLI/configure si hiciera falta) para volver a 'login:'.
            print("[=] La sesion ya se encontraba autenticada en el Juniper. "
                  "Cerrando sesion para validar la version de JUNOS en el login...")
            for _ in range(4):
                child.sendline("exit")
                idx_exit = child.expect([r"login:", r"\(yes\)", pexpect.TIMEOUT, pexpect.EOF], timeout=10)
                if idx_exit == 1:
                    # 'Exit with uncommitted changes? [yes,no] (yes)'
                    child.sendline("yes")
                    idx_exit = child.expect([r"login:", pexpect.TIMEOUT, pexpect.EOF], timeout=10)
                    idx_exit = 0 if idx_exit == 0 else 2
                if idx_exit == 0:
                    break
            else:
                print_ascii_fail()
                raise RuntimeError("No se pudo regresar al prompt 'login:' del Juniper para validar la version de JUNOS.")

        print("[*] Prompt 'login:' detectado. Ingresando usuario 'root'...")
        child.sendline("root")

        # --- Verificar si el Juniper pide password tras el usuario 'root' ---
        # Si aparece 'Password:', significa que el equipo ya tiene una
        # contrasena de root configurada, es decir, ya fue provisionado
        # previamente: se omite el resto de la configuracion.
        # --- PASO C: Validar version de JUNOS en el banner del login ---
        # Debe aparecer exactamente '--- JUNOS 20.2R2.11 Kernel 64-bit FLEX'.
        # Cualquier otro banner, o llegar al prompt sin banner, es version
        # incorrecta y lleva a la alerta de downgrade.
        print("[*] Validando version de JUNOS...")
        idx_login = child.expect([
            r"Password:",
            r"---\s*JUNOS[^\r\n]*[\r\n]",
            r"root@[^\r\n]*%",
            pexpect.TIMEOUT,
            pexpect.EOF
        ], timeout=20)

        if idx_login == 0:
            print("[=] El Juniper solicito 'Password:' tras ingresar 'root': "
                  "esto indica que ya se encuentra configurado.")
            _minicom_exit(child)
            _print_green_banner(
                "EL JUNIPER YA ESTABA CONFIGURADO. Se omite el resto de los "
                "pasos de configuracion automatica para este equipo."
            )
            mark_step_completed(
                "juniper_config",
                {"juniper_console_device": used_device, "juniper_already_configured": True}
            )
            return

        banner = child.after.strip() if idx_login == 1 and isinstance(child.after, str) else ""
        if banner:
            print(f"\n[*] Banner de JUNOS detectado: {banner}")
        else:
            print("\n[!] No se detecto el banner '--- JUNOS ...' tras ingresar el usuario 'root'.")
        idx_auth = 1 if JUNOS_EXPECTED_BANNER in banner else 0

        if idx_auth != 1:
            # --- Version incorrecta: instruir downgrade manual y cerrar el programa ---
            RED = "\033[91m\033[1m"
            RESET = "\033[0m"
            print(f"\n{RED}Version JUNIPER Incorrecta!!! Realizar Downgrade de Juniper...{RESET}\n")

            downgrade_msg = (
                "###Downgrade Juniper\n"
                "#Conecte cable consola a Juniper\n"
                "sudo apt install putty\n"
                "sudo putty -serial /dev/ttyUSB0 -sercfg 9600,8,n,1,N\n"
                "#si da error la USB0 cambiar por USB1\n"
                "#Coloque memoria usb con la imagen del juniper\n"
                "shutdown -r now\n"
                "#Mantenga latecla ESC presionada\n"
                "#dentro del bios de la juniper seleccione BOOT MANAGER\n"
                "#Seleccione la usb con laimagen\n"
                "#Instale la imagen"
            )
            _print_yellow_banner(downgrade_msg)

            input("Presione enter para continuar...")

            print_ascii_fail()
            print("[!] Cerrando gf_provisioning.py para realizar el downgrade manual del Juniper.")
            sys.exit(1)  # El 'finally' de juniper_config() cierra minicom durante el unwind

        print("[✓] Version de JUNOS validada correctamente.")

        # Esperar el prompt de shell antes de entrar al cli
        _juniper_expect_or_fail(
            child,
            [r"%\s"],
            timeout=20,
            error_msg="No se detecto el prompt de shell ('%') del Juniper tras el login."
        )

        # --- PASO D: Entrar al CLI y modo de configuracion ---
        print("[*] Entrando al CLI del Juniper...")
        child.sendline("cli")
        _juniper_expect_or_fail(
            child, [r">\s"], timeout=20,
            error_msg="No se detecto el prompt operacional ('>') tras ejecutar 'cli'."
        )

        child.sendline("configure")
        _juniper_expect_or_fail(
            child, [r"#\s"], timeout=20,
            error_msg="No se detecto el prompt de configuracion ('#') tras ejecutar 'configure'."
        )

        # --- PASO E: Contrasena de root-authentication ---
        print("[*] Configurando root-authentication plain-text-password...")
        child.sendline("set system root-authentication plain-text-password")
        _juniper_expect_or_fail(
            child, [r"[Nn]ew password:"], timeout=20,
            error_msg="No se recibio el prompt 'New password:' de JUNOS."
        )
        child.sendline("google123")
        _juniper_expect_or_fail(
            child, [r"[Rr]etype new password:"], timeout=20,
            error_msg="No se recibio el prompt 'Retype new password:' de JUNOS."
        )
        child.sendline("google123")
        _juniper_expect_or_fail(
            child, [r"#\s"], timeout=20,
            error_msg="No se regreso al prompt de configuracion tras fijar la contrasena de root."
        )

        print("[*] Ejecutando commit (root-authentication)...")
        child.sendline("commit")
        _juniper_expect_or_fail(
            child, [r"commit complete"], timeout=60,
            error_msg="El 'commit' de root-authentication no reporto 'commit complete'."
        )

        # --- PASO F: Eliminar chassis auto-image-upgrade ---
        print("[*] Eliminando chassis auto-image-upgrade...")
        child.sendline("delete chassis auto-image-upgrade")
        _juniper_expect_or_fail(
            child, [r"#\s"], timeout=20,
            error_msg="No se regreso al prompt de configuracion tras 'delete chassis auto-image-upgrade'."
        )

        child.sendline("commit")
        _juniper_expect_or_fail(
            child, [r"commit complete"], timeout=60,
            error_msg="El 'commit' de 'delete chassis auto-image-upgrade' no reporto 'commit complete'."
        )

        # --- PASO G: Wildcard range (limpieza y seteo de interfaces) ---
        wildcard_commands = [
            "wildcard range delete interfaces et-0/0/[0-31] unit 0 family inet",
            "wildcard range delete interfaces et-0/0/[0-31]:[0-3] unit 0 family inet",
            "wildcard range delete interfaces xe-0/0/[0-31]:[0-3] unit 0 family inet",
            "wildcard range delete interfaces et-0/0/[0-31] unit 0",
            "wildcard range delete interfaces et-0/0/[0-31]:[0-3] unit 0",
            "wildcard range delete interfaces xe-0/0/[0-31]:[0-3] unit 0",
            "wildcard range set interfaces et-0/0/[0-31] unit 0 family ethernet-switching",
            "wildcard range set interfaces xe-0/0/[0-31]:[0-3] unit 0 family ethernet-switching",
        ]
        print("[*] Ejecutando comandos 'wildcard range' sobre las interfaces...")
        for wc_cmd in wildcard_commands:
            child.sendline(wc_cmd)
            _juniper_expect_or_fail(
                child, [r"#\s"], timeout=30,
                error_msg=f"No se regreso al prompt de configuracion tras: '{wc_cmd}'."
            )

        print("[*] Ejecutando commit final de interfaces...")
        child.sendline("commit")
        _juniper_expect_or_fail(
            child, [r"commit complete"], timeout=60,
            error_msg="El 'commit' final de interfaces no reporto 'commit complete'."
        )

        # --- PASO H: Salir de configuracion y validaciones finales ---
        child.sendline("exit")
        _juniper_expect_or_fail(
            child, [r">\s"], timeout=20,
            error_msg="No se regreso al modo operacional ('>') tras 'exit' de configure."
        )

        print("[*] Revisando alarmas del sistema (antes de rescue save)...")
        child.sendline("show system alarms")
        _juniper_expect_or_fail(
            child, [r">\s"], timeout=20,
            error_msg="No se recibio respuesta de 'show system alarms'."
        )

        print("[*] Guardando configuracion de rescate (rescue save)...")
        child.sendline("request system configuration rescue save")
        _juniper_expect_or_fail(
            child, [r">\s"], timeout=30,
            error_msg="No se recibio confirmacion de 'request system configuration rescue save'."
        )

        print("[*] Revisando alarmas del sistema (despues de rescue save)...")
        child.sendline("show system alarms")
        _juniper_expect_or_fail(
            child, [r">\s"], timeout=20,
            error_msg="No se recibio respuesta de 'show system alarms' (segunda revision)."
        )

        # --- PASO I: Salir del CLI y reiniciar el equipo ---
        print("[*] Saliendo del CLI de JUNOS...")
        child.sendline("exit")
        _juniper_expect_or_fail(
            child, [r"%\s", r"login:"], timeout=20,
            error_msg="No se regreso al prompt de shell tras salir del CLI."
        )

        print("[*] Ejecutando 'shutdown -r now' para reiniciar el Juniper...")
        child.sendline("shutdown -r now")
        # El equipo comienza a reiniciar y la sesion serial se vuelve inestable;
        # no se espera un prompt especifico, solo se da tiempo a que el comando se envie.
        time.sleep(5)

    finally:
        # --- PASO J: Salir de minicom (Ctrl+A, X) sin importar el resultado anterior ---
        _minicom_exit(child)

    _print_green_banner("CONFIGURACION DEL JUNIPER COMPLETADA EXITOSAMENTE.")
    mark_step_completed("juniper_config", {"juniper_console_device": used_device})

# Racks fuente: se empieza en LEGO_ZPE_FIRST_HOST y, si falla, se sigue con
# la IP +1 (.137, .138, ...) hasta probar LEGO_ZPE_MAX_HOSTS racks.
LEGO_ZPE_FIRST_HOST = "172.24.125.136"
LEGO_ZPE_MAX_HOSTS = 10


def _lego_zpe_source_hosts():
    """IPs a probar en orden, sin pasar de .254 y sin incluir la IP de este
    mismo rack."""
    state = load_state()
    own_ip = state.get("config", {}).get("ip_address")
    prefix, first = LEGO_ZPE_FIRST_HOST.rsplit(".", 1)
    hosts = []
    for last in range(int(first), 255):
        ip = f"{prefix}.{last}"
        if ip == own_ip:
            continue
        hosts.append(ip)
        if len(hosts) == LEGO_ZPE_MAX_HOSTS:
            break
    return hosts
LEGO_ZPE_REL_PATH = "lego-infra/lego_setup/lego_avocent_zpe_console_server"


def download_lego_zpe_console_server():
    """Antes de zpe_config(): copia la carpeta
    ~/lego-infra/lego_setup/lego_avocent_zpe_console_server desde el rack fuente
    (primero .136 y, si falla, .137, .138... hasta LEGO_ZPE_MAX_HOSTS racks)
    a la misma ruta en este rack. Se baja primero a
    una carpeta temporal; si ya existia una version, se deja respaldada como
    lego_avocent_zpe_console_server.bak (solo la ultima)."""
    if is_step_completed("download_lego_zpe_console_server"):
        print("[=] Paso 'download_lego_zpe_console_server' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO: Descarga de lego_avocent_zpe_console_server desde el rack fuente ---")
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    user_home = f"/home/{sudo_user}"
    dest = os.path.join(user_home, LEGO_ZPE_REL_PATH)
    parent = os.path.dirname(dest)
    name = os.path.basename(dest)
    tmp_dir = os.path.join(parent, f".{name}.download")
    backup = f"{dest}.bak"

    os.makedirs(parent, exist_ok=True)
    downloaded = os.path.join(tmp_dir, name)
    source = None
    errors = []
    hosts = _lego_zpe_source_hosts()
    for host in hosts:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        os.makedirs(tmp_dir)
        print(f"[*] Descargando ~/{LEGO_ZPE_REL_PATH} desde {host}...")
        try:
            # Ruta remota relativa al home de testusr en el rack fuente (= ~/...).
            # 2 intentos por rack y timeout de conexion corto, para no
            # quedarse esperando en un rack apagado antes de pasar al siguiente.
            _retry_download(
                lambda h=host: _scp_download_once("testusr", h, LEGO_ZPE_REL_PATH, tmp_dir,
                                                  scp_opts="-o ConnectTimeout=10"),
                f"SCP de {name} desde {host}",
                max_retries=2, base_delay=5,
            )
        except RuntimeError as e:
            errors.append(f"{host}: {e}")
            print(f"[!] No se pudo descargar desde {host}. Probando el siguiente rack...")
            continue
        if os.path.isdir(downloaded) and os.listdir(downloaded):
            source = host
            break
        errors.append(f"{host}: la carpeta llego vacia o no existe")
        print(f"[!] En {host} la carpeta llego vacia o no existe. Probando el siguiente rack...")

    if not source:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        print_ascii_fail(f"No se pudo descargar '{name}' de ningun rack fuente.")
        raise RuntimeError(
            f"No se pudo descargar ~/{LEGO_ZPE_REL_PATH} desde "
            f"{hosts[0]} a {hosts[-1]} ({len(hosts)} racks):\n  " + "\n  ".join(errors)
        )

    if os.path.exists(dest):
        shutil.rmtree(backup, ignore_errors=True)
        os.rename(dest, backup)
        print(f"[*] La version anterior quedo respaldada en {backup}.")
    os.rename(downloaded, dest)
    shutil.rmtree(tmp_dir, ignore_errors=True)

    n_files = sum(len(files) for _, _, files in os.walk(dest))
    print(f"[✓] {dest} listo ({n_files} archivos, copiados desde {source}).")
    mark_step_completed("download_lego_zpe_console_server", {"lego_zpe_source_host": source})


def zpe_config():
    if is_step_completed("zpe_config"):
        print("[=] Paso 'zpe_config' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO: Configuracion Automatica del ZPE via Consola Serial ---")

    mensaje = (
        "Conecte cable consola al puerto CONSOLE del ZPE y el otro extremo "
        "a un puerto USB 3.0 del Superlogics/ABMX."
    )

    # --- PASO A: Exigir ENTER del usuario y validar el cable de consola antes de continuar ---
    child, used_device = _wait_for_console_connection_enter(mensaje, ["/dev/ttyUSB0", "/dev/ttyUSB1"], 115200)
    child.logfile_read = sys.stdout

    zpe_mac = None
    already_configured = False

    try:
        # --- PASO B: Login automatico (user: admin / password: admin) ---
        # Los patrones no se anclan al final de linea: minicom refresca su
        # barra de estado periodicamente, lo que rompe un anclaje estricto.
        print("[*] Buscando prompt de login del ZPE...")
        child.sendline("")
        idx = child.expect([
            r"nodegrid login:",
            r"[Uu]ser(name)?:",
            r"\[admin@nodegrid[^\]]*\]#\s",
            pexpect.TIMEOUT,
            pexpect.EOF
        ], timeout=20)

        if idx == 0:
            # --- El hostname ya es 'nodegrid' -> el ZPE ya fue configurado previamente ---
            print("[=] Se detecto el prompt 'nodegrid login:': "
                  "esto indica que el ZPE ya se encuentra configurado.")
            already_configured = True
            print("[*] Enviando usuario 'admin' para extraer la MAC...")
            child.sendline("admin")
            idx2 = child.expect([r"[Pp]ass(word)?:", pexpect.TIMEOUT, pexpect.EOF], timeout=20)
            if idx2 != 0:
                print_ascii_fail()
                raise RuntimeError("No se recibio el prompt 'password:' del ZPE tras enviar el usuario.")
            print("[*] Prompt 'password:' detectado. Enviando password 'admin'...")
            child.sendline("admin")
            idx3 = child.expect([r"#\s", pexpect.TIMEOUT, pexpect.EOF], timeout=20)
            if idx3 != 0:
                print_ascii_fail()
                raise RuntimeError("No se recibio el prompt de shell ('#') del ZPE tras el login.")
        elif idx == 1:
            print("[*] Prompt 'user:' detectado. Enviando usuario 'admin'...")
            child.sendline("admin")
            idx2 = child.expect([r"[Pp]ass(word)?:", pexpect.TIMEOUT, pexpect.EOF], timeout=20)
            if idx2 != 0:
                print_ascii_fail()
                raise RuntimeError("No se recibio el prompt 'password:' del ZPE tras enviar el usuario.")
            print("[*] Prompt 'password:' detectado. Enviando password 'admin'...")
            child.sendline("admin")
            idx3 = child.expect([r"#\s", pexpect.TIMEOUT, pexpect.EOF], timeout=20)
            if idx3 != 0:
                print_ascii_fail()
                raise RuntimeError("No se recibio el prompt de shell ('#') del ZPE tras el login.")
        elif idx == 2:
            print("[=] La sesion ya se encontraba autenticada en el ZPE.")
        else:
            print_ascii_fail()
            raise RuntimeError("No se detecto el prompt 'user:' del ZPE tras conectar por consola.")

        print("[✓] Login en el ZPE completado.")

        # --- PASO C: Navegar a network_connections y leer la MAC de ETH1 ---
        print("[*] Consultando /settings/network_connections...")
        child.sendline("cd /settings/network_connections")
        idx = child.expect([r"#\s", pexpect.TIMEOUT, pexpect.EOF], timeout=20)
        if idx != 0:
            print_ascii_fail()
            raise RuntimeError("No se pudo entrar a /settings/network_connections en el ZPE.")

        child.sendline("show")
        idx = child.expect([r"#\s", pexpect.TIMEOUT, pexpect.EOF], timeout=45)
        if idx != 0:
            print_ascii_fail()
            raise RuntimeError("No se recibio la salida del comando 'show' en el ZPE.")

        show_output = child.before

        eth1_idx = show_output.find("ETH1")
        if eth1_idx == -1:
            print_ascii_fail()
            raise RuntimeError("No se encontro la seccion 'ETH1' en la salida de 'show' del ZPE.")

        section = show_output[eth1_idx:]
        next_eth_idx = section.find("ETH", 4)
        next_hotspot_idx = section.find("hotspot")
        end_candidates = [i for i in (next_eth_idx, next_hotspot_idx) if i != -1]
        section = section[:min(end_candidates)] if end_candidates else section

        mac_matches = re.findall(r'([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})', section)
        if not mac_matches:
            print_ascii_fail()
            raise RuntimeError("No se pudo extraer la direccion MAC de ETH1 en la salida del ZPE.")

        zpe_mac = mac_matches[0].lower()
        print(f"[+] MAC ETH1 (ZPE) detectada: {zpe_mac}")

    finally:
        # --- PASO D: Salir de minicom (Ctrl+A, X). Se ejecuta una sola vez,
        # tanto en el camino exitoso como en cualquier fallo anterior. ---
        _minicom_exit(child)

    # --- PASO E: Guardar la MAC del ZPE en el estado ---
    mark_step_completed("zpe_config", {"zpe_console_device": used_device, "zpe_mac": zpe_mac, "zpe_already_configured": already_configured})

    # --- PASO F: Actualizar /etc/dhcp/dhcpd.conf con la MAC real del ZPE ---
    print("[*] Actualizando /etc/dhcp/dhcpd.conf con la MAC real del ZPE...")
    _set_dhcp_host_mac("zpe", zpe_mac, "10.0.0.253")

    print("[*] Reiniciando servicios DHCP (IPv4 e IPv6)...")
    run_interactive("sudo systemctl restart isc-dhcp-server")
    run_interactive("sudo systemctl restart isc-dhcp-server6")

    if already_configured:
        _print_green_banner(
            "EL ZPE YA ESTABA CONFIGURADO. Se extrajo la MAC y se actualizó el DHCP."
        )
        return

    _print_green_banner("CONFIGURACION DEL ZPE COMPLETADA EXITOSAMENTE.")


def lego_config_zpe_allports():
    """Despues de zpe_config(): configura todos los puertos del ZPE corriendo
    lego_config_avocent_zpe_allports.sh por SSH contra admin@10.0.0.253, desde
    ~/lego-infra/lego_setup/lego_avocent_zpe_console_server."""
    if is_step_completed("lego_config_zpe_allports"):
        print("[=] Paso 'lego_config_zpe_allports' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO: Configuracion de todos los puertos del ZPE (lego_config_avocent_zpe_allports.sh) ---")
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    zpe_script_dir = f"/home/{sudo_user}/{LEGO_ZPE_REL_PATH}"
    ssh_cmd = (
        f"cd {zpe_script_dir} && "
        "ssh -t -t -v -o ConnectTimeout=10 admin@10.0.0.253 < lego_config_avocent_zpe_allports.sh"
    )
    print(f"[CMD Interactive] {ssh_cmd}")
    ssh_child = _spawn_bash(ssh_cmd, encoding="utf-8", timeout=600)
    ssh_child.logfile_read = sys.stdout

    # Se atiende el prompt '(admin@10.0.0.253) Password:' cada vez que
    # aparezca (enviando 'admin'), y la confirmacion de host key si sale,
    # hasta que la sesion SSH termine (EOF).
    password_prompts = 0
    deadline = time.time() + 600
    while True:
        remaining = max(1, int(deadline - time.time()))
        idx = ssh_child.expect([
            r"\(admin@10\.0\.0\.253\)\s*[Pp]assword:",
            r"admin@10\.0\.0\.253's [Pp]assword:",
            r"Are you sure you want to continue connecting",
            pexpect.EOF,
            pexpect.TIMEOUT
        ], timeout=remaining)

        if idx in (0, 1):
            password_prompts += 1
            if password_prompts > 3:
                print_ascii_fail("El ZPE rechazo el password 'admin' 3 veces.")
                ssh_child.close(force=True)
                raise RuntimeError("El ZPE (10.0.0.253) rechazo el password 'admin' por SSH.")
            print("\n[*] Prompt '(admin@10.0.0.253) Password:' detectado. Enviando password 'admin'...")
            ssh_child.sendline("admin")
        elif idx == 2:
            print("\n[*] Confirmando host key del ZPE (yes)...")
            ssh_child.sendline("yes")
        elif idx == 3:
            if password_prompts == 0:
                print("[=] La sesion SSH finalizo sin solicitar password (posible autenticacion por llave).")
            break
        else:
            print_ascii_fail()
            ssh_child.close(force=True)
            raise RuntimeError("Timeout esperando que finalice lego_config_avocent_zpe_allports.sh via SSH (10.0.0.253).")

    ssh_child.close()
    if ssh_child.exitstatus not in (0, None):
        print_ascii_fail()
        raise RuntimeError(
            f"Error ejecutando lego_config_avocent_zpe_allports.sh via SSH (Exit code: {ssh_child.exitstatus})"
        )

    mark_step_completed("lego_config_zpe_allports")
    _print_green_banner("CONFIGURACION DE PUERTOS DEL ZPE (allports) COMPLETADA EXITOSAMENTE.")
    
PING_INSTRUMENTS_HOSTS = ("10.0.0.254", "10.0.0.253")
PING_INSTRUMENTS_MAX_RETRIES = 3


def _ping_once(host):
    """Un ping (3 paquetes, 2s de espera por respuesta). True si responde."""
    cmd = ["ping", "-c", "3", "-W", "2", host]
    print(f"[CMD] {' '.join(cmd)}")
    result = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    print(result.stdout)
    return result.returncode == 0


def ping_instruments():
    """Al terminar la configuracion del ZPE: reinicia los servicios DHCP y
    valida que 10.0.0.254 y luego 10.0.0.253 respondan a ping. Cada host se
    reintenta hasta PING_INSTRUMENTS_MAX_RETRIES veces; si no responde se
    muestra una alerta de falla."""
    if is_step_completed("ping_instruments"):
        print("[=] Paso 'ping_instruments' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO: Ping a instrumentos (10.0.0.254 y 10.0.0.253) ---")
    print("[*] Reiniciando servicios DHCP (IPv4 e IPv6)...")
    run_interactive("sudo systemctl restart isc-dhcp-server")
    run_interactive("sudo systemctl restart isc-dhcp-server6")
    _green_wait(10, "Esperando tras reiniciar DHCP")

    failed = []
    for host in PING_INSTRUMENTS_HOSTS:
        print(f"[*] Validando respuesta de {host}...")
        ok = _ping_once(host)
        retries = 0
        while not ok and retries < PING_INSTRUMENTS_MAX_RETRIES:
            retries += 1
            print(f"[!] {host} no respondio. Reintento {retries}/{PING_INSTRUMENTS_MAX_RETRIES} en 10s...")
            time.sleep(10)
            ok = _ping_once(host)
        if ok:
            print(f"[✓] {host} responde a ping.")
            continue
        failed.append(host)
        sys.stdout.write("\a")  # campana de la terminal
        sys.stdout.flush()
        _print_red_banner(
            f"ALERTA: {host} NO responde a ping despues de "
            f"{PING_INSTRUMENTS_MAX_RETRIES} reintentos.\n"
            "\n"
            "Verifique cableado, alimentacion del equipo y la configuracion DHCP."
        )

    if failed:
        print_ascii_fail(f"Ping a instrumentos fallo: {', '.join(failed)}")
        raise RuntimeError(f"Sin respuesta de ping de: {', '.join(failed)}")

    mark_step_completed("ping_instruments")
    _print_green_banner("PING A INSTRUMENTOS (10.0.0.254 y 10.0.0.253) EXITOSO.")


def _scp_download_once(remote_user, remote_host, remote_path, destination=".", scp_opts=""):
    cmd = f"scp -r {scp_opts + ' ' if scp_opts else ''}{remote_user}@{remote_host}:{remote_path} {destination}"
    print(f"[CMD Interactive] {cmd}")

    child = _spawn_bash(cmd, encoding="utf-8", timeout=None)
    child.logfile_read = sys.stdout

    while True:
        idx = child.expect([
            r"Are you sure you want to continue connecting",
            r"[pP]assword:",
            pexpect.EOF,
            pexpect.TIMEOUT
        ], timeout=600)

        if idx == 0:
            child.sendline("yes")
        elif idx == 1:
            child.sendline(SUDO_PASSWORD)
        elif idx == 2:
            break
        elif idx == 3:
            child.close(force=True)
            raise RuntimeError(f"Timeout copiando '{remote_path}' desde {remote_host}.")

    child.close()
    if child.exitstatus != 0:
        raise RuntimeError(
            f"Error copiando '{remote_path}' desde {remote_host} (Exit code: {child.exitstatus})."
        )

def _scp_download(remote_user, remote_host, remote_path, destination="."):
    """Descarga (recursivamente) 'remote_path' desde 'remote_user@remote_host' hacia
    'destination' via scp, manejando el prompt de huella SSH y de contrasena
    (se usa SUDO_PASSWORD, siguiendo la misma convencion que run_scp_from_mirror
    y download_python_tools). Con reintentos (backoff exponencial) ante fallos
    transitorios de red; el banner de FALLO solo se muestra si se agotan
    todos los intentos."""
    try:
        _retry_download(
            lambda: _scp_download_once(remote_user, remote_host, remote_path, destination),
            f"SCP de '{remote_path}' desde {remote_host}"
        )
    except RuntimeError:
        print_ascii_fail(f"No se pudo copiar '{remote_path}' desde {remote_host}.")
        raise

def _run_shell_sequence(commands, timeout=600):
    """Ejecuta 'commands' UNO POR UNO (sin encadenarlos con '&&' en una sola linea)
    dentro de una UNICA sesion de bash persistente, para que efectos como 'cd'
    se mantengan de un comando al siguiente, igual que si se tecleasen a mano
    en una terminal. Maneja automaticamente cualquier prompt de 'sudo' que
    aparezca en medio de la secuencia."""
    print("[*] Ejecutando secuencia de comandos (sesion de shell persistente):")
    for c in commands:
        print(f"    $ {c}")

    if SUDO_PASSWORD and not _is_root():
        # Activa sudo en la terminal nueva y luego abre el bash interactivo
        # (mismo proceso/sesion, asi que sudo ya no pide contrasena).
        child = pexpect.spawn("bash", ["-c", _SUDO_PRIME + "exec bash"], env=_sudo_env(),
                              encoding="utf-8", timeout=timeout)
    else:
        child = pexpect.spawn("bash", encoding="utf-8", timeout=timeout)
    child.logfile_read = sys.stdout

    try:
        for cmd in commands:
            marker = f"__CMDDONE_{uuid.uuid4().hex}__"
            # Se envia el comando y el marcador de finalizacion en una sola
            # linea compuesta (una unica llamada a sendline). Si se enviaran
            # en dos sendline() separados, y 'cmd' dispara un prompt de sudo,
            # el segundo sendline podria "colarse" como si fuera la respuesta
            # al prompt de contrasena, ya que sudo lee directo de la terminal.
            child.sendline(f"{cmd}; echo {marker}$?")

            exit_code = None
            while exit_code is None:
                idx = child.expect([
                    rf"{marker}(\d+)",
                    r"\[sudo\] password for .*:?",
                    r"[pP]assword:",
                    pexpect.TIMEOUT,
                    pexpect.EOF
                ], timeout=timeout)

                if idx == 0:
                    exit_code = int(child.match.group(1))
                elif idx in (1, 2):
                    child.sendline(SUDO_PASSWORD)
                else:
                    print_ascii_fail()
                    raise RuntimeError(f"Timeout/EOF ejecutando '{cmd}' en la secuencia de shell.")

            if exit_code != 0:
                print_ascii_fail()
                raise RuntimeError(f"El comando '{cmd}' fallo con codigo de salida {exit_code}.")
    finally:
        try:
            child.sendline("exit")
            child.close(force=True)
        except Exception:
            pass

def vrmu_util_config():
    if is_step_completed("vrmu_util_config"):
        print("[=] Paso 'vrmu_util_config' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO: Descarga y configuracion de VRMU Util / Viperfish-DVC ---")

    remote_host = "172.24.125.172"
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    remote_user = sudo_user
    home_dir = f"/home/{sudo_user}"

    # --- PASO 1: Descargar por SCP los directorios/archivos necesarios ---
    items_to_download = [
        "viperfish-dvc",
        "vrmu_util",
        "ledare_1_*",
        "FWContainer_EN_3_AP_00_02_00_09.bin",
    ]

    for item in items_to_download:
        remote_path = f"/home/{remote_user}/{item}"
        print(f"[*] Descargando '{item}' desde {remote_host}...")
        _scp_download(remote_user, remote_host, remote_path, destination=".")

    # --- PASO 2: Copiar la imagen 'tross' de viperfish-dvc/vin-sweep a /tftpboot/ ---
    # Comandos enviados por separado (no encadenados con '&&'), como pasos independientes.
    # /tftpboot/ requiere permisos elevados, de ahi el 'sudo' en el cp.
    print("[*] Copiando imagen 'tross' a /tftpboot/...")
    _run_shell_sequence([
        "cd viperfish-dvc/vin-sweep/",
        "sudo cp -r tross /tftpboot/",
    ])

    # --- PASO 3: Copiar vrmu_util al home del usuario y darle permisos de ejecucion ---
    # Comandos enviados por separado (no encadenados con '&&'), como pasos independientes.
    print("[*] Copiando vrmu_util al home y asignando permisos...")

    downloaded_vrmu_path = os.path.abspath("vrmu_util")
    home_vrmu_path = os.path.join(home_dir, "vrmu_util")

    if (os.path.exists(downloaded_vrmu_path) and os.path.exists(home_vrmu_path)
            and os.path.samefile(downloaded_vrmu_path, home_vrmu_path)):
        # El script ya se ejecuto desde el home del usuario, por lo que 'vrmu_util'
        # descargado en el PASO 1 ya es el mismo archivo que '~/vrmu_util'.
        # 'cp' fallaria con "same file", asi que solo aplicamos el chmod.
        print("[=] 'vrmu_util' ya se encuentra en el home del usuario. Omitiendo la copia, solo se ajustan permisos...")
        _run_shell_sequence([
            "cd",
            "chmod 777 vrmu_util",
        ])
    else:
        _run_shell_sequence([
            "cd",
            "cp vrmu_util ~",
            "chmod 777 vrmu_util",
        ])

    print("[✓] Configuracion de VRMU Util completada exitosamente.")
    mark_step_completed("vrmu_util_config")

def tross_capture_mac():
    if is_step_completed("tross_capture_mac"):
        print("[=] Paso 'tross_capture_mac' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO: Captura de la MAC del Tross ---")

    _print_yellow_banner("Por favor, introduzca la direccion MAC del Tross.")
    mac_input = input("MAC del Tross: ").strip()

    # Normalizamos: nos quedamos solo con los caracteres hexadecimales,
    # sin importar si el usuario la escribio con ':', '-', espacios o sin
    # ningun separador, y luego reconstruimos el formato con ':' cada 2 caracteres.
    clean_mac = re.sub(r'[^0-9a-fA-F]', '', mac_input)

    if len(clean_mac) != 12:
        print_ascii_fail()
        raise ValueError(
            f"La MAC ingresada no es valida (se esperaban 12 caracteres hexadecimales, "
            f"se obtuvieron {len(clean_mac)}): '{mac_input}'"
        )

    tross_mac = ":".join(clean_mac[i:i + 2] for i in range(0, 12, 2)).lower()
    print(f"[+] MAC normalizada del Tross: {tross_mac}")

    mark_step_completed("tross_capture_mac", {"tross_mac": tross_mac})

    # --- Actualizar /etc/dhcp/dhcpd.conf con la MAC real del Tross ---
    print("[*] Actualizando /etc/dhcp/dhcpd.conf con la MAC real del Tross...")
    _set_dhcp_host_mac("tross", tross_mac, "10.0.0.251")

    print("[✓] MAC del Tross capturada y aplicada exitosamente.")

# ==============================================================================
# TROSS_CONFIG(): configuracion automatica del Tross via consola serial
# (relay por el puerto 17 del ZPE) + reconfiguracion de red del ZPE + VRMU.
# ==============================================================================

# Acepta cualquier hostname entre "root@" y ":" (vacio, "(none)" o uno real),
# ya que varia segun el momento del boot.
TROSS_PROMPT = r"root@[^:\r\n]*:[^\r\n]*"

# Ancla "=>" al inicio de linea y al final del buffer, para no confundirlo
# con apariciones de "=>" dentro del log normal de boot (ej. "bootCount 0 => 1").
UBOOT_PROMPT = r"\r\n=> $"

# Aviso del gateway de consola del ZPE (Nodegrid) cuando la sesion queda en
# modo solo lectura: ninguna tecla enviada llega al Tross. La unica
# recuperacion conocida en ese caso es reiniciar el propio ZPE.
ZPE_READONLY_MARKER = "[read-only -- use ^X t ? for help]"

class _ZpeConsoleReadOnlyError(RuntimeError):
    """Consola del ZPE atascada en modo solo lectura. TROSS_CONFIG() la
    captura para pedir el reinicio del ZPE y reintentar."""
    pass

def _paced_sendline(child, line, delay=0.4):
    """Envia una linea a la consola con una breve pausa posterior, para no
    saturar al equipo remoto con comandos consecutivos."""
    child.sendline(line)
    time.sleep(delay)

def _print_red_banner(message):
    """Imprime un mensaje de alerta en rojo con borde. A diferencia de
    print_ascii_fail(), soporta mensajes multilinea."""
    RED = "\033[91m\033[1m"
    RESET = "\033[0m"
    border = "=" * 80
    print(f"\n{RED}{border}")
    for line in message.split("\n"):
        print(f"[!] {line}")
    print(f"{border}{RESET}\n")

def _green_wait(seconds, label="Esperando"):
    """Espera 'seconds' segundos mostrando un contador regresivo en verde."""
    GREEN = "\033[92m"
    RESET = "\033[0m"
    print(f"[*] {label}: esperando {seconds}s...")
    start = time.time()
    while True:
        elapsed = int(time.time() - start)
        if elapsed >= seconds:
            break
        remaining = seconds - elapsed
        sys.stdout.write(f"\r{GREEN}[{label}] Tiempo restante: {remaining}s...{RESET}")
        sys.stdout.flush()
        time.sleep(1)
    sys.stdout.write(f"\r{GREEN}[{label}] Completado.{' ' * 20}{RESET}\n")

def _update_state_config(extra):
    """Actualiza state['config'] sin marcar ningun paso como completado."""
    state = load_state()
    state.setdefault("config", {}).update(extra)
    save_state(state)

def _mac_plus_offset(mac, offset):
    """Suma 'offset' al ultimo octeto de una MAC ('xx:xx:xx:xx:xx:xx')."""
    parts = mac.split(":")
    last = (int(parts[-1], 16) + offset) % 256
    parts[-1] = f"{last:02x}"
    return ":".join(parts)

def _zpe_console_take_control(child):
    """Toma control de escritura de un puerto de consola relay del ZPE que
    abrio en modo solo lectura, con la secuencia Ctrl-X, t."""
    print("[*] Tomando control de escritura de la consola (Ctrl-X, t)...")
    child.send(chr(0x18))  # Ctrl-X
    time.sleep(0.3)
    child.send("t")
    time.sleep(0.3)

def _drain_buffered_output(child, idle_timeout=0.3):
    """Descarta el scrollback ya bufferizado en la sesion (el ZPE lo vuelca
    al conectar) leyendo en modo no bloqueante hasta que no llegue nada
    nuevo durante 'idle_timeout'."""
    try:
        while True:
            child.read_nonblocking(size=65536, timeout=idle_timeout)
    except pexpect.exceptions.TIMEOUT:
        pass
    except pexpect.exceptions.EOF:
        pass

def _open_zpe_console_telnet(port, timeout=45, take_control=False):
    """Abre una sesion telnet al puerto serial relay del ZPE (Nodegrid) que
    da acceso a la consola del Tross conectada fisicamente al puerto 17.

    take_control=True manda la toma de control (Ctrl-X, t) justo despues de
    conectar; usar solo cuando la conexion se abre antes de un boot en vivo,
    ya que enviarla sobre un prompt idle ('=>' o 'root@:') contamina el
    buffer de comandos del equipo. La toma de control reactiva (solo si se
    detecta el aviso de solo lectura) vive en _tross_ensure_logged_in."""
    cmd = f"telnet 10.0.0.253 {port}"
    print(f"[CMD Interactive] {cmd}")
    child = _spawn_bash(cmd, encoding="utf-8", timeout=timeout)
    child.logfile_read = sys.stdout
    idx = child.expect([r"Escape character is", pexpect.TIMEOUT, pexpect.EOF], timeout=20)
    if idx != 0:
        # La conexion misma fallo (ZPE inalcanzable, "No route to host",
        # "Connection refused", etc.) o nunca respondio. Cortamos aca con un
        # error claro en vez de seguir de largo (toma de control, pedido de
        # reinicio fisico, espera de autoboot) sobre una sesion muerta, que
        # termina fallando mas tarde con un mensaje que no refleja la causa real.
        output = (child.before or "").strip()
        try:
            child.close(force=True)
        except Exception:
            pass
        print_ascii_fail(
            f"No se pudo conectar a la consola del ZPE (telnet 10.0.0.253 {port}). "
            f"Verifique que el ZPE este encendido y accesible en la red."
        )
        raise RuntimeError(
            f"No se pudo abrir la consola del ZPE (10.0.0.253:{port}): {output or 'sin respuesta'}"
        )
    if take_control:
        _zpe_console_take_control(child)
    _drain_buffered_output(child)
    return child

def _zpe_console_exit(child):
    """Sale de una sesion de consola relay del ZPE con Ctrl+5 seguido de 'q'.
    Segura de llamar mas de una vez sobre el mismo 'child'."""
    if child is None or getattr(child, "closed", False):
        return
    print("[*] Saliendo de la consola relay del ZPE (Ctrl+5, q)...")
    try:
        child.send(chr(0x1D))  # Ctrl+5
        time.sleep(0.5)
        child.sendline("q")
        child.expect([pexpect.EOF, pexpect.TIMEOUT], timeout=15)
    except Exception as e:
        print(f"[!] Advertencia: no se pudo confirmar la salida limpia de la consola del ZPE ({e}).")
    finally:
        try:
            child.close(force=True)
        except Exception:
            pass
        os.system("clear")

def _uboot_break_spam(child, max_seconds=180, spam_window=25):
    """Interrumpe el autoboot del Tross. Espera en silencio (sin enviar
    teclas) hasta leer 'Hit any key to stop autoboot:', y recien ahi manda
    teclas de interrupcion durante 'spam_window' segundos. Enter y espacio
    son las unicas teclas validas: las teclas de control (Ctrl-C, Ctrl-X,
    etc.) son interceptadas por el gateway de consola del ZPE antes de
    llegar al equipo."""
    print("[*] Esperando (sin enviar teclas aun) el mensaje 'Hit any key to stop autoboot:' del Tross...")
    idx = child.expect([r"Hit any key to stop autoboot", pexpect.TIMEOUT, pexpect.EOF], timeout=max_seconds)
    if idx != 0:
        print_ascii_fail("No se recibio el mensaje 'Hit any key to stop autoboot:' del Tross.")
        raise RuntimeError("Timeout esperando 'Hit any key to stop autoboot:' en el Tross.")

    print("[✓] 'Hit any key to stop autoboot:' detectado. Probando teclas de interrupcion...")
    candidate_keys = ["\r", " "]
    deadline = time.time() + spam_window
    i = 0
    while time.time() < deadline:
        key = candidate_keys[i % len(candidate_keys)]
        i += 1
        child.send(key)
        idx = child.expect([UBOOT_PROMPT, pexpect.TIMEOUT, pexpect.EOF], timeout=0.2)
        if idx == 0:
            print("[✓] Prompt '=>' de U-Boot detectado.")
            return
        if idx == 2:
            print_ascii_fail(
                "La sesion de consola se cerro inesperadamente al intentar interrumpir el "
                "autoboot (posible tecla reservada por el gateway del ZPE)."
            )
            raise RuntimeError("EOF inesperado interrumpiendo el autoboot del Tross.")
        if ZPE_READONLY_MARKER in (child.before or ""):
            print_ascii_fail(
                "La consola del ZPE quedo en modo solo-lectura: ninguna tecla llega al Tross."
            )
            raise _ZpeConsoleReadOnlyError(
                "La consola relay del ZPE esta en modo solo-lectura (aviso "
                f"'{ZPE_READONLY_MARKER}' detectado)."
            )
    print_ascii_fail(
        "Se detecto 'Hit any key to stop autoboot:' pero no se logro interrumpir el "
        "arranque (nunca aparecio el prompt '=>')."
    )
    raise RuntimeError("No se pudo interrumpir el autoboot del Tross a tiempo.")

def _uboot_cmd_check(child, cmd, expected_substrings, timeout=45, fail_msg=None):
    """Envia 'cmd' en U-Boot y valida que TODAS las cadenas en
    'expected_substrings' (str o lista) aparezcan en la respuesta antes del
    siguiente prompt '=>'. Si no, banner de fallo + RuntimeError."""
    if isinstance(expected_substrings, str):
        expected_substrings = [expected_substrings]
    print(f"[CMD U-Boot] {cmd}")
    _paced_sendline(child, cmd)
    idx = child.expect([UBOOT_PROMPT, pexpect.TIMEOUT, pexpect.EOF], timeout=timeout)
    output = child.before or ""
    if idx != 0 or not all(s in output for s in expected_substrings):
        print_ascii_fail(fail_msg or f"Respuesta inesperada del Tross tras el comando '{cmd}'.")
        raise RuntimeError(f"Fallo validando la respuesta de U-Boot para '{cmd}'.")
    print(f"[✓] Respuesta validada para '{cmd}'.")
    return output

def _wait_for_pattern_with_enters(child, pattern, max_seconds, interval=5, label="Esperando"):
    """Envia ENTER cada 'interval' segundos (hasta 'max_seconds' en total)
    mostrando un contador en verde, hasta que 'pattern' aparezca en el stream.
    Devuelve True si se encontro el patron, False si se agoto el tiempo."""
    GREEN = "\033[92m"
    RESET = "\033[0m"
    elapsed = 0
    while elapsed < max_seconds:
        child.sendline("")
        idx = child.expect([pattern, pexpect.TIMEOUT, pexpect.EOF], timeout=interval)
        if idx == 0:
            sys.stdout.write(f"\r{GREEN}[{label}] Completado en {elapsed}s.{' ' * 20}{RESET}\n")
            return True
        if idx == 2:
            return False
        if ZPE_READONLY_MARKER in (child.before or ""):
            print_ascii_fail(
                "La consola del ZPE quedo en modo solo-lectura: ninguna tecla llega al Tross."
            )
            raise _ZpeConsoleReadOnlyError(
                "La consola relay del ZPE esta en modo solo-lectura (aviso "
                f"'{ZPE_READONLY_MARKER}' detectado)."
            )
        elapsed += interval
        sys.stdout.write(f"\r{GREEN}[{label}] Tiempo transcurrido: {elapsed}s (max {max_seconds}s)...{RESET}")
        sys.stdout.flush()
    sys.stdout.write(f"\r{GREEN}[{label}] Tiempo agotado tras {max_seconds}s.{' ' * 20}{RESET}\n")
    return False

def _wait_silently_for_pattern(child, pattern, max_seconds, poll_interval=5, label="Esperando"):
    """Como _wait_for_pattern_with_enters, pero sin enviar ninguna tecla
    mientras espera. Se usa tras un 'reset' real: cualquier tecla enviada
    durante la ventana 'Hit any key to stop autoboot' interrumpiria el
    autoboot en vez de dejarlo avanzar solo hasta 'login:'."""
    GREEN = "\033[92m"
    RESET = "\033[0m"
    elapsed = 0
    while elapsed < max_seconds:
        idx = child.expect([pattern, pexpect.TIMEOUT, pexpect.EOF], timeout=poll_interval)
        if idx == 0:
            sys.stdout.write(f"\r{GREEN}[{label}] Completado en {elapsed}s.{' ' * 20}{RESET}\n")
            return True
        if idx == 2:
            return False
        elapsed += poll_interval
        sys.stdout.write(f"\r{GREEN}[{label}] Tiempo transcurrido: {elapsed}s (max {max_seconds}s)...{RESET}")
        sys.stdout.flush()
    sys.stdout.write(f"\r{GREEN}[{label}] Tiempo agotado tras {max_seconds}s.{' ' * 20}{RESET}\n")
    return False

def _run_tross_cmd_and_wait(child, cmd, max_wait_seconds, poll_interval=5, label="Esperando",
                             prompt_pattern=None):
    """Envia 'cmd' dentro de la sesion del Tross y espera a que regrese el
    prompt (por defecto TROSS_PROMPT), mostrando un contador en verde mientras
    dura la espera. Devuelve el texto acumulado (child.before) una vez que el
    prompt aparece. Lanza RuntimeError si se agota 'max_wait_seconds' o si la
    sesion se cierra (EOF) antes de tiempo."""
    prompt_pattern = prompt_pattern or TROSS_PROMPT
    GREEN = "\033[92m"
    RESET = "\033[0m"
    print(f"[CMD Tross] {cmd}")
    _paced_sendline(child, cmd)
    elapsed = 0
    while True:
        idx = child.expect([prompt_pattern, pexpect.TIMEOUT, pexpect.EOF], timeout=poll_interval)
        if idx == 0:
            sys.stdout.write(f"\r{GREEN}[{label}] Completado en {elapsed}s.{' ' * 20}{RESET}\n")
            return child.before or ""
        if idx == 2:
            print_ascii_fail(f"La sesion del Tross se cerro inesperadamente durante '{cmd}'.")
            raise RuntimeError(f"EOF inesperado esperando la finalizacion de '{cmd}'.")
        if ZPE_READONLY_MARKER in (child.before or ""):
            print_ascii_fail(
                "La consola del ZPE quedo en modo solo-lectura: ninguna tecla llega al Tross."
            )
            raise _ZpeConsoleReadOnlyError(
                "La consola relay del ZPE esta en modo solo-lectura (aviso "
                f"'{ZPE_READONLY_MARKER}' detectado)."
            )
        elapsed += poll_interval
        sys.stdout.write(f"\r{GREEN}[{label}] Tiempo transcurrido: {elapsed}s (max {max_wait_seconds}s)...{RESET}")
        sys.stdout.flush()
        if elapsed >= max_wait_seconds:
            print_ascii_fail(f"Timeout esperando que finalice '{cmd}' en el Tross.")
            raise RuntimeError(f"Timeout ({max_wait_seconds}s) esperando la finalizacion de '{cmd}'.")

def _run_local_cmd_with_wait(cmd, max_wait_seconds, poll_interval=10, label="Esperando"):
    """Ejecuta 'cmd' localmente (bash -c) mostrando un contador en verde
    mientras corre, hasta 'max_wait_seconds'. Devuelve (output, exit_code)
    sin lanzar excepcion por codigo de salida no-cero (el llamador decide
    que hacer con la salida, ya que aqui lo relevante es el TEXTO de
    respuesta, no solo el exit code)."""
    GREEN = "\033[92m"
    RESET = "\033[0m"
    marker = f"__CMDDONE_{uuid.uuid4().hex}__"
    print(f"[CMD Local] {cmd}")
    child = _spawn_bash(f"{cmd}; echo {marker}$?", encoding="utf-8",
                           timeout=max_wait_seconds + 60)
    child.logfile_read = sys.stdout
    elapsed = 0
    while True:
        idx = child.expect([rf"{marker}(\d+)", pexpect.TIMEOUT, pexpect.EOF], timeout=poll_interval)
        if idx == 0:
            exit_code = int(child.match.group(1))
            output = child.before or ""
            child.close(force=True)
            sys.stdout.write(f"\r{GREEN}[{label}] Completado en {elapsed}s.{' ' * 20}{RESET}\n")
            return output, exit_code
        if idx == 2:
            child.close(force=True)
            print_ascii_fail(f"La sesion local se cerro inesperadamente ejecutando '{cmd}'.")
            raise RuntimeError(f"EOF inesperado ejecutando '{cmd}'.")
        elapsed += poll_interval
        sys.stdout.write(f"\r{GREEN}[{label}] Tiempo transcurrido: {elapsed}s (max {max_wait_seconds}s)...{RESET}")
        sys.stdout.flush()
        if elapsed >= max_wait_seconds:
            child.close(force=True)
            print_ascii_fail(f"Timeout esperando que finalice '{cmd}'.")
            raise RuntimeError(f"Timeout ({max_wait_seconds}s) esperando la finalizacion de '{cmd}'.")

def _tross_do_login(child):
    """Ingresa las credenciales root/google en el prompt 'login:' del Tross
    y deja la sesion en TROSS_PROMPT. Factorizado porque se usa desde varias
    etapas (boot inicial, tras 'reset' post-imager, y desde el resumen de
    sesion _tross_ensure_logged_in)."""
    print("[*] Ingresando credenciales de login (root / google)...")
    _paced_sendline(child, "root")
    idx = child.expect([r"[Pp]assword:", pexpect.TIMEOUT, pexpect.EOF], timeout=20)
    if idx != 0:
        print_ascii_fail()
        raise RuntimeError("No se recibio el prompt 'Password:' del Tross tras el usuario 'root'.")
    _paced_sendline(child, "google")
    idx = child.expect([TROSS_PROMPT, pexpect.TIMEOUT, pexpect.EOF], timeout=20)
    if idx != 0:
        print_ascii_fail()
        raise RuntimeError("No se pudo iniciar sesion en el Tross (root/google).")

def _tross_netboot_and_login(child):
    """Desde el prompt '=>' de U-Boot, corre el boot por red (netboot) hacia
    el kernel del Tross, espera el prompt 'login:' y loguea. Se asume que el
    U-Boot ya fue flasheado (etapa 'tross_uboot_flashed')."""
    _paced_sendline(
        child, "setenv ipaddr 10.0.0.251;setenv netmask 255.255.0.0;setenv gatewayip 10.0.0.254"
    )
    child.expect([UBOOT_PROMPT, pexpect.TIMEOUT], timeout=20)
    _paced_sendline(child, "setenv serverip 10.0.0.254")
    child.expect([UBOOT_PROMPT, pexpect.TIMEOUT], timeout=20)
    _paced_sendline(child, "setenv goog_boot netboot;setenv verify-sig 0;run set_ramboot")
    child.expect([UBOOT_PROMPT, pexpect.TIMEOUT], timeout=20)
    print("[CMD U-Boot] tftpboot 0x70000000 tross/combined.uImage;run boot_kernel")
    _paced_sendline(child, "tftpboot 0x70000000 tross/combined.uImage;run boot_kernel")

    if not _wait_for_pattern_with_enters(child, r"login:", max_seconds=180, interval=5,
                                          label="Esperando prompt 'login:' del Tross"):
        print_ascii_fail("No se recibio el prompt 'login:' del Tross tras el boot por red.")
        raise RuntimeError("Timeout esperando el prompt 'login:' del Tross.")

    _tross_do_login(child)

def _tross_ensure_logged_in(child):
    """Punto de entrada comun para dejar al Tross logueado (TROSS_PROMPT) al
    reconectar la consola, ya sea la primera vez en la etapa o al resumir
    una corrida anterior. Detecta el estado de la sesion y hace lo minimo
    necesario para llegar a un prompt de shell:
      - Ya esta en TROSS_PROMPT -> no hace nada.
      - Esta en 'login:' -> loguea directamente.
      - Esta en '=>' de U-Boot -> corre el netboot completo y loguea.
      - Esta en plena ventana 'Hit any key to stop autoboot' -> espera en
        silencio a que el autoboot termine solo, sin interrumpirlo.

    Si el sondeo inicial no reconoce ningun estado y se detecta el aviso de
    sesion solo lectura del ZPE, reintenta la toma de control una vez antes
    de escalar a _ZpeConsoleReadOnlyError."""
    idx = child.expect([
        TROSS_PROMPT, r"login:", UBOOT_PROMPT, r"Hit any key to stop autoboot",
        pexpect.TIMEOUT, pexpect.EOF
    ], timeout=5)
    if idx == 3:
        print("[!] Se detecto la ventana 'Hit any key to stop autoboot' al reconectar. "
              "Esperando en silencio a que el autoboot termine solo...")
        if not _wait_silently_for_pattern(child, r"login:", max_seconds=210, poll_interval=5,
                                           label="Esperando 'login:' (autoboot en curso al reconectar)"):
            print_ascii_fail("No se recibio el prompt 'login:' tras esperar el autoboot al reconectar.")
            raise RuntimeError("Timeout esperando 'login:' tras reconectar en plena ventana de autoboot.")
        _tross_do_login(child)
        return
    if idx == 0:
        print("[=] La sesion del Tross ya estaba logueada.")
        return
    if idx == 1:
        print("[*] La sesion del Tross esta en el prompt 'login:'. Ingresando credenciales...")
        _tross_do_login(child)
        return
    if idx == 2:
        print("[*] La sesion del Tross esta en el prompt '=>' de U-Boot. Booteando Linux por red...")
        _tross_netboot_and_login(child)
        return

    # Sin match en el sondeo pasivo: se manda un ENTER y se vuelve a sondear.
    _paced_sendline(child, "")
    idx = child.expect([TROSS_PROMPT, r"login:", UBOOT_PROMPT, pexpect.TIMEOUT, pexpect.EOF], timeout=30)
    if idx == 0:
        print("[=] La sesion del Tross ya estaba logueada.")
        return
    if idx == 1:
        print("[*] La sesion del Tross esta en el prompt 'login:'. Ingresando credenciales...")
        _tross_do_login(child)
        return
    if idx == 2:
        print("[*] La sesion del Tross esta en el prompt '=>' de U-Boot. Booteando Linux por red...")
        _tross_netboot_and_login(child)
        return

    saw_readonly = ZPE_READONLY_MARKER in (child.before or "")
    if saw_readonly:
        print("[!] Se detecto el aviso de sesion solo-lectura. Reintentando toma de control (Ctrl-X, t)...")
        _zpe_console_take_control(child)
        _drain_buffered_output(child)
        _paced_sendline(child, "")
        idx = child.expect([TROSS_PROMPT, r"login:", UBOOT_PROMPT, pexpect.TIMEOUT, pexpect.EOF], timeout=30)
        if idx == 0:
            print("[=] La sesion del Tross ya estaba logueada.")
            return
        if idx == 1:
            print("[*] La sesion del Tross esta en el prompt 'login:'. Ingresando credenciales...")
            _tross_do_login(child)
            return
        if idx == 2:
            print("[*] La sesion del Tross esta en el prompt '=>' de U-Boot. Booteando Linux por red...")
            _tross_netboot_and_login(child)
            return
        if ZPE_READONLY_MARKER in (child.before or ""):
            print_ascii_fail(
                "La consola del ZPE sigue en modo solo-lectura tras reintentar la toma de control."
            )
            raise _ZpeConsoleReadOnlyError(
                "La consola relay del ZPE esta en modo solo-lectura (aviso "
                f"'{ZPE_READONLY_MARKER}' detectado) tras reconectar."
            )

    print_ascii_fail("No se pudo determinar el estado actual de la sesion del Tross al reconectar.")
    raise RuntimeError("Estado desconocido de la sesion del Tross al reconectar.")

def _tross_reconfigure_zpe_eth1():
    """Se conecta por SSH a admin@10.0.0.253 (ZPE) y configura ETH1 en modo
    estatico (10.0.0.253/8, gateway 10.0.0.254), validando el 'show' contra
    la respuesta esperada, y hace 'commit' + 'exit' confirmando la perdida de
    cambios no comiteados con 'yes'."""
    print("[*] Conectando por SSH a admin@10.0.0.253 para reconfigurar ETH1...")
    ssh_cmd = "ssh admin@10.0.0.253"
    print(f"[CMD Interactive] {ssh_cmd}")
    child = _spawn_bash(ssh_cmd, encoding="utf-8", timeout=60)
    child.logfile_read = sys.stdout

    idx = child.expect([
        r"Are you sure you want to continue connecting",
        r"[Pp]assword:",
        pexpect.TIMEOUT,
        pexpect.EOF
    ], timeout=45)

    if idx == 0:
        child.sendline("yes")
        idx = child.expect([r"[Pp]assword:", pexpect.TIMEOUT, pexpect.EOF], timeout=45)
        if idx != 0:
            print_ascii_fail()
            raise RuntimeError("No se recibio el prompt de password SSH del ZPE tras aceptar el fingerprint.")
    elif idx != 1:
        print_ascii_fail()
        raise RuntimeError("No se recibio el prompt de password SSH del ZPE (10.0.0.253).")

    print("[*] Enviando password 'admin'...")
    child.sendline("admin")
    idx = child.expect([r"#\s", pexpect.TIMEOUT, pexpect.EOF], timeout=45)
    if idx != 0:
        print_ascii_fail()
        raise RuntimeError("No se pudo autenticar por SSH contra el ZPE (10.0.0.253).")

    commands = [
        "cd /settings/network_connections/ETH1",
        "set ipv4_mode=static",
        "set ipv4_address=10.0.0.253",
        "set ipv4_bitmask=8",
        "set ipv4_gateway=10.0.0.254",
    ]
    for cmd in commands:
        child.sendline(cmd)
        idx = child.expect([r"#\s", pexpect.TIMEOUT, pexpect.EOF], timeout=30)
        if idx != 0:
            print_ascii_fail()
            child.close(force=True)
            raise RuntimeError(f"El ZPE no respondio como se esperaba tras el comando '{cmd}'.")

    child.sendline("show")
    idx = child.expect([r"#\s", pexpect.TIMEOUT, pexpect.EOF], timeout=30)
    if idx != 0:
        print_ascii_fail()
        child.close(force=True)
        raise RuntimeError("No se recibio la salida del comando 'show' tras configurar ETH1.")

    show_output = child.before or ""
    required_lines = [
        "name: ETH1",
        "type: ethernet",
        "ethernet_interface = eth1",
        "ipv4_mode = static",
        "ipv4_address = 10.0.0.253",
        "ipv4_bitmask = 8",
        "ipv4_gateway = 10.0.0.254",
    ]
    if not all(line in show_output for line in required_lines):
        print_ascii_fail(
            "La salida de 'show' en ETH1 no coincide con lo esperado tras la "
            "reconfiguracion. Se requiere revisión manual (atencion del operador)."
        )
        child.close(force=True)
        raise RuntimeError("Validacion de 'show' en ETH1 fallo tras la reconfiguracion del ZPE.")

    print("[✓] Configuracion de ETH1 validada correctamente.")

    child.sendline("commit")
    child.expect([r"#\s", pexpect.TIMEOUT, pexpect.EOF], timeout=45)

    child.sendline("exit")
    idx = child.expect([
        r"Uncommited changes will be lost\. Confirm exit\? \(yes, no\)",
        r"#\s",
        pexpect.TIMEOUT,
        pexpect.EOF
    ], timeout=20)
    if idx == 0:
        child.sendline("yes")
        child.expect([pexpect.EOF, pexpect.TIMEOUT], timeout=20)

    child.close(force=True)
    print("[✓] Sesion SSH hacia el ZPE cerrada.")

def TROSS_CONFIG():
    """Configuracion automatica completa del Tross: registra su MAC en el
    DHCP, lo bootea y flashea via consola serial, reconfigura la red del
    ZPE, detecta el lease de red del Tross y corre el flasheo/actualizacion
    de firmware con vrmu_util (ver _tross_config_attempt para el detalle de
    las 13 etapas).

    Si la consola del ZPE queda atascada en modo solo lectura
    (_ZpeConsoleReadOnlyError), pide al operador que reinicie el ZPE y
    reintenta _tross_config_attempt(): como cada etapa tiene su propia
    bandera en tross_config.json, el reintento retoma en la etapa que
    fallo en vez de repetir todo desde cero."""
    if is_tross_step_completed("TROSS_CONFIG"):
        print("[=] Paso 'TROSS_CONFIG' ya fue ejecutado previamente. Omitiendo...")
        return

    while True:
        try:
            _tross_config_attempt()
            return
        except _ZpeConsoleReadOnlyError as e:
            print(f"[!] {e}")
            _print_red_banner(
                "La consola del ZPE quedo atascada en modo solo-lectura y no se pudo "
                "recuperar automaticamente.\n"
                "\n"
                "Por favor reinicie (apague y encienda) el propio ZPE y presione ENTER "
                "en cuanto haya vuelto a encender."
            )
            input("Presione ENTER despues de reiniciar el ZPE...")
            _green_wait(60, "Esperando a que el ZPE termine de levantar")
            print("[*] Reintentando TROSS_CONFIG (retomando en la ultima etapa pendiente)...")

def _tross_stage_dhcp(tross_mac):
    """ETAPA 1/13: aplicar la MAC del Tross en /etc/dhcp/dhcpd.conf y
    reiniciar los servicios DHCP."""
    if is_tross_step_completed("tross_dhcp_applied"):
        print("[=] Etapa 'tross_dhcp_applied' ya fue ejecutada previamente. Omitiendo...")
        return
    print("--- ETAPA 1/13: Aplicar la MAC del Tross en /etc/dhcp/dhcpd.conf ---")

    print(f"[*] Asegurando que /etc/dhcp/dhcpd.conf tenga la MAC del Tross ({tross_mac})...")
    _set_dhcp_host_mac("tross", tross_mac, "10.0.0.251")

    print("[*] Reiniciando servicios DHCP (IPv4 e IPv6)...")
    run_interactive("sudo systemctl restart isc-dhcp-server")
    run_interactive("sudo systemctl restart isc-dhcp-server6")

    mark_tross_step_completed("tross_dhcp_applied")

def _tross_stage_flash_uboot():
    """ETAPA 2/13: conectar la consola, pedir el reinicio fisico manual del
    Tross, interrumpir el autoboot, flashear U-Boot (sf probe/erase/write/
    erase) y confirmar que el equipo vuelve a quedar vivo en el prompt '=>'."""
    if is_tross_step_completed("tross_uboot_flashed"):
        print("[=] Etapa 'tross_uboot_flashed' ya fue ejecutada previamente. Omitiendo...")
        return
    print("--- ETAPA 2/13: Interrumpir el arranque y flashear U-Boot del Tross ---")

    _print_yellow_banner(
        "Conecte un cable consola (TROSS) al puerto CONSOLE del TROSS y el "
        "otro extremo al puerto 17 del ZPE."
    )
    input("Presione ENTER para continuar...")

    child = _open_zpe_console_telnet(7017, take_control=True)
    try:
        # El ZPE vuelca el scrollback del ultimo boot al conectar (no es en
        # vivo), por eso se pide el reinicio fisico recien ahora.
        _print_yellow_banner(
            "Ya se establecio la conexion a la consola del Tross. Ahora reinicie "
            "FISICAMENTE el Tross de forma manual (apague y encienda, o presione "
            "el boton de reset) y presione ENTER en cuanto lo haya hecho."
        )
        input("Presione ENTER despues de reiniciar manualmente el Tross...")

        _uboot_break_spam(child)

        # --- tftpboot del uboot, con reintento completo del bloque si la
        # respuesta no coincide con lo esperado ---
        while True:
            _paced_sendline(
                child, "setenv ipaddr 10.0.0.251;setenv netmask 255.255.0.0;setenv gatewayip 10.0.0.254"
            )
            child.expect([UBOOT_PROMPT, pexpect.TIMEOUT], timeout=20)
            _paced_sendline(child, "setenv serverip 10.0.0.254")
            child.expect([UBOOT_PROMPT, pexpect.TIMEOUT], timeout=20)

            print("[CMD U-Boot] tftpboot 0x60000000 tross/uboot_planet-hurricane3.bin")
            _paced_sendline(child, "tftpboot 0x60000000 tross/uboot_planet-hurricane3.bin")
            idx = child.expect([r"Load address: 0x60000000", pexpect.TIMEOUT, pexpect.EOF], timeout=90)
            output = child.before or ""
            required = [
                "Change GMAC speed to 1000MB",
                "Using gmac-0@mdk device",
                "TFTP from server 10.0.0.254",
                "our IP address is 10.0.0.251",
                "Filename 'tross/uboot_planet-hurricane3.bin'",
            ]
            if idx == 0 and all(m in output for m in required):
                print("[✓] Respuesta de 'tftpboot' (paso1) validada correctamente.")
                child.expect([UBOOT_PROMPT, pexpect.TIMEOUT], timeout=20)
                break
            print("[!] La respuesta de 'tftpboot' no cumplio lo esperado (paso1). Reintentando paso1...")

        _uboot_cmd_check(
            child, "sf probe",
            "SF: Detected MX25L12805 with page size 256 Bytes, erase size 64 KiB, total 16 MiB"
        )
        _uboot_cmd_check(
            child, "sf erase 0x0 0x100000",
            "SF: 1048576 bytes @ 0x0 Erased: OK"
        )
        _uboot_cmd_check(
            child, "sf write 0x60000000 0x0 0x100000",
            "SF: 1048576 bytes @ 0x0 Written: OK"
        )
        _uboot_cmd_check(
            child, "sf erase 0x1c0000 0x10000",
            "SF: 65536 bytes @ 0x1c0000 Erased: OK"
        )

        print("[CMD U-Boot] reset")
        _paced_sendline(child, "reset")
        _uboot_break_spam(child)
        print("[✓] U-Boot flasheado; el Tross quedo esperando en el prompt '=>'.")
    finally:
        _zpe_console_exit(child)

    mark_tross_step_completed("tross_uboot_flashed")

def _tross_stage_boot_linux():
    """ETAPA 3/13: bootear Linux por red desde el '=>' de U-Boot, loguear y
    validar la version de kernel (uname -a)."""
    if is_tross_step_completed("tross_linux_booted"):
        print("[=] Etapa 'tross_linux_booted' ya fue ejecutada previamente. Omitiendo...")
        return
    print("--- ETAPA 3/13: Bootear Linux por red y validar el kernel ---")

    child = _open_zpe_console_telnet(7017)
    try:
        _tross_ensure_logged_in(child)

        _paced_sendline(child, "killall rcS")
        child.expect([TROSS_PROMPT, pexpect.TIMEOUT, pexpect.EOF], timeout=30)

        _run_tross_cmd_and_wait(
            child, "uname -a", max_wait_seconds=30, poll_interval=5,
            label="Validando kernel del Tross"
        )
        uname_output = child.before or ""
        if "4.19.238-planet-hurricane3 #1" not in uname_output:
            print_ascii_fail("La version de kernel del Tross no coincide con la esperada (uname -a).")
            raise RuntimeError("Validacion de 'uname -a' fallo en el Tross.")
        print("[✓] Kernel del Tross validado (4.19.238-planet-hurricane3 #1).")
    finally:
        _zpe_console_exit(child)

    mark_tross_step_completed("tross_linux_booted")

def _tross_stage_download_imageset():
    """ETAPA 4/13: descargar imageset.tgz por TFTP (con reintento ante
    mismatch de MAC o timeout transitorio de red) y validar 'ls' + 'md5sum'."""
    if is_tross_step_completed("tross_imageset_downloaded"):
        print("[=] Etapa 'tross_imageset_downloaded' ya fue ejecutada previamente. Omitiendo...")
        return
    print("--- ETAPA 4/13: Descargar y validar imageset.tgz por TFTP ---")

    child = _open_zpe_console_telnet(7017)
    try:
        _tross_ensure_logged_in(child)

        _paced_sendline(child, "cd /tmp")
        child.expect([TROSS_PROMPT, pexpect.TIMEOUT, pexpect.EOF], timeout=20)

        MAC_MISMATCH_MARKERS = ("server write failed", "Network is unreachable")
        TRANSIENT_FAILURE_MARKERS = ("Retry limit exceeded", "server read timed out")
        TFTP_MAX_AUTO_RETRIES = 3
        transient_retries = 0

        while True:
            tftp_output = _run_tross_cmd_and_wait(
                child, "tftp -g -r tross/imageset.tgz 10.0.0.254",
                max_wait_seconds=600, poll_interval=5,
                label="Descargando imageset.tgz por tftp"
            )
            is_mac_mismatch = any(m in tftp_output for m in MAC_MISMATCH_MARKERS)
            is_transient_failure = any(m in tftp_output for m in TRANSIENT_FAILURE_MARKERS)
            if is_mac_mismatch:
                _print_red_banner(
                    "La MAC del Tross no coincide. Corrijala en otra terminal con:\n"
                    "\n"
                    "sudo gedit /etc/dhcp/dhcpd.conf\n"
                    "\n"
                    "y reinicie los servicios con:\n"
                    "\n"
                    "sudo systemctl restart isc-dhcp-server\n"
                    "sudo systemctl restart isc-dhcp-server6\n"
                    "\n"
                    "Presione ENTER para continuar."
                )
                input("Presione ENTER para continuar...")
                continue
            if is_transient_failure:
                # Timeout de red, no mismatch de MAC: probablemente
                # transitorio (se ha visto acompañado de un corte breve del
                # link durante la espera). Se reintenta solo hasta
                # TFTP_MAX_AUTO_RETRIES veces; si sigue fallando se alerta al
                # operador y se espera su ENTER.
                if transient_retries < TFTP_MAX_AUTO_RETRIES:
                    transient_retries += 1
                    print(
                        f"[!] La descarga de imageset.tgz por TFTP fallo por timeout. "
                        f"Reintento automatico {transient_retries}/{TFTP_MAX_AUTO_RETRIES} en 10s..."
                    )
                    time.sleep(10)
                    continue
                sys.stdout.write("\a")  # campana de la terminal
                sys.stdout.flush()
                _print_red_banner(
                    f"ALERTA: La descarga de imageset.tgz por TFTP fallo por timeout "
                    f"{TFTP_MAX_AUTO_RETRIES + 1} veces seguidas "
                    "('Retry limit exceeded' / 'server read timed out'), no por "
                    "mismatch de MAC.\n"
                    "\n"
                    "Verifique la conectividad de red hacia 10.0.0.254 (cable, link, "
                    "servicio tftp) antes de continuar.\n"
                    "\n"
                    f"Presione ENTER para reintentar la descarga "
                    f"(se haran otros {TFTP_MAX_AUTO_RETRIES} reintentos automaticos)."
                )
                input("Presione ENTER para continuar...")
                transient_retries = 0
                continue
            print("[✓] Descarga de imageset.tgz completada sin errores de red.")
            break

        if not _wait_for_pattern_with_enters(child, r"root@[^:\r\n]*:/tmp", max_seconds=240, interval=5,
                                              label="Esperando prompt '.../tmp'"):
            print_ascii_fail("No se recibio el prompt de shell en /tmp tras esperar 4 minutos.")
            raise RuntimeError("Timeout esperando el prompt de shell en /tmp del Tross.")

        ls_output = _run_tross_cmd_and_wait(child, "ls", max_wait_seconds=30, poll_interval=5,
                                             label="Listando /tmp")
        expected_files = ["StatsWB.Flow.lock", "StatsWB.Port.lock", "core", "imageset.tgz", "sandcastle"]
        if not all(f in ls_output for f in expected_files):
            print_ascii_fail("El listado de /tmp en el Tross no contiene los archivos esperados.")
            raise RuntimeError("Validacion de 'ls' fallo en el Tross.")
        print("[✓] Listado de /tmp validado correctamente.")

        md5_output = _run_tross_cmd_and_wait(
            child, "md5sum imageset.tgz", max_wait_seconds=45, poll_interval=5,
            label="Calculando md5sum de imageset.tgz"
        )
        if "3e52decb2b76aa84f83c5ae97e520c77" not in md5_output:
            print_ascii_fail("El md5sum de imageset.tgz no coincide con el esperado.")
            raise RuntimeError("Validacion de 'md5sum' fallo en el Tross.")
        print("[✓] md5sum de imageset.tgz validado correctamente.")
    finally:
        _zpe_console_exit(child)

    mark_tross_step_completed("tross_imageset_downloaded")

def _tross_stage_run_imager():
    """ETAPA 5/13: extraer e imagear el Tross (tar + imager, ~20 minutos) y
    validar el tail de la respuesta."""
    if is_tross_step_completed("tross_imager_done"):
        print("[=] Etapa 'tross_imager_done' ya fue ejecutada previamente. Omitiendo...")
        return
    print("--- ETAPA 5/13: Extraer e imagear el Tross (tar + imager, ~20 minutos) ---")

    child = _open_zpe_console_telnet(7017)
    try:
        _tross_ensure_logged_in(child)
        _paced_sendline(child, "cd /tmp")
        child.expect([TROSS_PROMPT, pexpect.TIMEOUT, pexpect.EOF], timeout=20)

        imager_output = _run_tross_cmd_and_wait(
            child,
            "tar Oxzf imageset.tgz tools-cf.tgz | tar xz && netconfig=no ./imager ab",
            max_wait_seconds=1800, poll_interval=10,
            label="Ejecutando imager (aprox. 20 minutos)"
        )
        required_tail = [
            "md5 of '/tmp/imageset.tgz' = 142c29970d23c3e4819f144812a64b79",
            "sudo mount -a -t vfat",
            "Setting regionselect to a/0",
            "sync",
        ]
        if not all(s in imager_output for s in required_tail):
            print_ascii_fail(
                "La salida del comando 'imager' no contiene lo esperado. "
                "Se requiere atencion del operador."
            )
            raise RuntimeError("Validacion de la salida de 'imager' fallo en el Tross.")
        print("[✓] Imageo del Tross completado y validado correctamente.")
    finally:
        _zpe_console_exit(child)

    mark_tross_step_completed("tross_imager_done")

def _tross_stage_bootenv():
    """ETAPA 6/13: reiniciar el Tross, configurar bootcase_1/bootdelay,
    guardar el entorno (saveenv) y volver a loguear tras el reset final."""
    if is_tross_step_completed("tross_bootenv_saved"):
        print("[=] Etapa 'tross_bootenv_saved' ya fue ejecutada previamente. Omitiendo...")
        return
    print("--- ETAPA 6/13: Guardar bootcase_1/bootdelay y volver a loguear ---")

    child = _open_zpe_console_telnet(7017)
    try:
        _tross_ensure_logged_in(child)

        print("[CMD Tross] reboot")
        _paced_sendline(child, "reboot")
        _uboot_break_spam(child)

        _paced_sendline(child, 'setenv bootcase_1 "bootcount 2;run pri_cf_bootcmd"')
        child.expect([UBOOT_PROMPT, pexpect.TIMEOUT], timeout=20)
        _paced_sendline(child, "setenv bootdelay 3")
        child.expect([UBOOT_PROMPT, pexpect.TIMEOUT], timeout=20)

        _uboot_cmd_check(
            child, "saveenv",
            ["Saving Environment to SPI Flash...",
             "SF: Detected MX25L12805 with page size 256 Bytes, erase size 64 KiB, total 16 MiB",
             "Erasing SPI flash...Writing to SPI flash...done"],
            timeout=45,
            fail_msg="La respuesta de 'saveenv' no es la esperada. Se requiere atencion del operador."
        )

        print("[CMD U-Boot] reset")
        _paced_sendline(child, "reset")
        # Espera en silencio: un ENTER durante la ventana 'Hit any key to
        # stop autoboot' que sigue al reset interrumpiria el autoboot.
        if not _wait_silently_for_pattern(child, r"login:", max_seconds=210, poll_interval=5,
                                           label="Esperando prompt 'login:' tras reset (sin enviar teclas)"):
            print_ascii_fail("No se recibio el prompt 'login:' del Tross tras 'reset'.")
            raise RuntimeError("Timeout esperando el prompt 'login:' del Tross tras 'reset'.")

        _tross_do_login(child)
    finally:
        _zpe_console_exit(child)

    mark_tross_step_completed("tross_bootenv_saved")

def _tross_stage_zpe_eth1():
    """ETAPA 7/13: reconfigurar ETH1 del ZPE via SSH (10.0.0.253 estatica)."""
    if is_tross_step_completed("tross_zpe_eth1_reconfigured"):
        print("[=] Etapa 'tross_zpe_eth1_reconfigured' ya fue ejecutada previamente. Omitiendo...")
        return
    print("--- ETAPA 7/13: Reconfigurar ETH1 del ZPE via SSH (10.0.0.253 estatica) ---")

    _tross_reconfigure_zpe_eth1()

    mark_tross_step_completed("tross_zpe_eth1_reconfigured")

def _tross_stage_lease(tross_mac):
    """ETAPA 8/13: reconectar la consola del Tross, detectar su 'lease' de
    red (a partir de las leases del ZPE) y validarlo con ping."""
    if is_tross_step_completed("tross_lease_detected"):
        print("[=] Etapa 'tross_lease_detected' ya fue ejecutada previamente. Omitiendo...")
        return
    print("--- ETAPA 8/13: Detectar el 'lease' de red del Tross y validarlo con ping ---")

    child = _open_zpe_console_telnet(7017)
    try:
        _tross_ensure_logged_in(child)

        target_mac = _mac_plus_offset(tross_mac, 2)
        print(f"[*] Buscando el lease asociado a la MAC {target_mac} (tross_mac + 2)...")

        # El lease puede tardar en aparecer si el Tross aun no renovo su
        # DHCP tras la reconfiguracion de ETH1 del ZPE.
        LEASE_WAIT_MAX_SECONDS = 180
        LEASE_WAIT_POLL_SECONDS = 15
        matches = []
        elapsed = 0
        while True:
            leases_output = _run_tross_cmd_and_wait(
                child, "cat /mnt/region_config/dhcpd/dhcpd.rymden.leases",
                max_wait_seconds=45, poll_interval=5, label="Leyendo leases del ZPE"
            )
            blocks = re.findall(r"lease\s+([\d.]+)\s*\{(.*?)\n\}", leases_output, re.DOTALL)
            matches = [ip for ip, body in blocks if target_mac.lower() in body.lower()]
            if matches:
                break
            if elapsed >= LEASE_WAIT_MAX_SECONDS:
                break
            print(f"[=] Todavia no aparece un lease para {target_mac}; puede que el Tross aun no haya "
                  f"renovado su DHCP contra la red recien reconfigurada. Reintentando en "
                  f"{LEASE_WAIT_POLL_SECONDS}s (maximo {LEASE_WAIT_MAX_SECONDS}s)...")
            _green_wait(LEASE_WAIT_POLL_SECONDS, "Esperando a que aparezca el lease del Tross")
            elapsed += LEASE_WAIT_POLL_SECONDS

        if not matches:
            print_ascii_fail(f"No se encontro ningun lease asociado a la MAC {target_mac} en el ZPE.")
            raise RuntimeError("No se pudo determinar 'tross_lease' a partir de las leases del ZPE.")

        tross_lease = matches[-1]
        print(f"[+] tross_lease detectado: {tross_lease}")

        print(f"[*] Pingueando {tross_lease} desde la consola del ZPE...")
        _paced_sendline(child, f"ping -c 3 {tross_lease}")
        idx = child.expect([r"64 bytes from", pexpect.TIMEOUT, pexpect.EOF], timeout=45)
        if idx != 0:
            print_ascii_fail(f"No se recibio respuesta de ping desde {tross_lease}.")
            raise RuntimeError("Validacion de 'ping' al tross_lease fallo.")
        child.expect([TROSS_PROMPT, pexpect.TIMEOUT, pexpect.EOF], timeout=20)
        print(f"[✓] Ping a {tross_lease} exitoso.")
    finally:
        _zpe_console_exit(child)

    mark_tross_step_completed("tross_lease_detected", {"tross_lease": tross_lease})

def _tross_stage_vrmu_flash(tross_lease):
    """ETAPA 9/13: flasheo del Tross via vrmu_util (comando repetido 2
    veces, con 10 minutos de espera forzosa entre corridas, ya que el
    flasheo sigue en curso en el Tross aunque el comando ya haya retornado)."""
    if is_tross_step_completed("tross_vrmu_flash_done"):
        print("[=] Etapa 'tross_vrmu_flash_done' ya fue ejecutada previamente. Omitiendo...")
        return
    print("--- ETAPA 9/13: Flasheo del Tross via vrmu_util (2 corridas, ~10 min c/u) ---")

    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    home_dir = f"/home/{sudo_user}"
    flash_cmd = (
        f"cd {home_dir} && ./vrmu_util --api=/rmu_util --api=/macros/flash "
        f"--hostname={tross_lease} --srec_prefix=ledare_1_8_5 --logtostderr "
        f"--envelope_enabled=false"
    )

    print("[*] Ejecutando vrmu_util (flash) - intento 1/2...")
    _run_local_cmd_with_wait(
        flash_cmd, max_wait_seconds=900, poll_interval=10,
        label="vrmu_util flash (intento 1/2)"
    )

    _green_wait(600, "Esperando los 10 minutos obligatorios antes de repetir el flash")

    print("[*] Ejecutando vrmu_util (flash) - intento 2/2...")
    _run_local_cmd_with_wait(
        flash_cmd, max_wait_seconds=900, poll_interval=10,
        label="vrmu_util flash (intento 2/2)"
    )

    mark_tross_step_completed("tross_vrmu_flash_done")

def _tross_stage_vrmu_upgrade(tross_lease):
    """ETAPA 10/13: actualizacion de firmware periferico via vrmu_util."""
    if is_tross_step_completed("tross_vrmu_upgrade_done"):
        print("[=] Etapa 'tross_vrmu_upgrade_done' ya fue ejecutada previamente. Omitiendo...")
        return
    print("--- ETAPA 10/13: Actualizacion de firmware periferico via vrmu_util ---")

    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    home_dir = f"/home/{sudo_user}"
    upgrade_cmd = (
        f"cd {home_dir} && ./vrmu_util --envelope_enabled=false --hostname={tross_lease} "
        f"--logtostderr --api=/api/peripheral/upgrade "
        f"--peripheral_firmware_filename=FWContainer_EN_3_AP_00_02_00_09.bin"
    )
    print("[*] Ejecutando vrmu_util (peripheral upgrade)...")
    upgrade_output, _ = _run_local_cmd_with_wait(
        upgrade_cmd, max_wait_seconds=900, poll_interval=10,
        label="vrmu_util peripheral upgrade"
    )

    if "INTERNAL: Upgrade failed: 1" in upgrade_output:
        print_ascii_fail("La actualizacion de firmware periferico del Tross fallo (Upgrade failed: 1).")
        raise RuntimeError("vrmu_util peripheral upgrade reporto 'Upgrade failed: 1'.")
    elif "INTERNAL: Upgrade failed: 2" in upgrade_output:
        print("[✓] vrmu_util peripheral upgrade completado (respuesta esperada: 'Upgrade failed: 2').")
    else:
        print_ascii_fail(
            "La respuesta de vrmu_util (peripheral upgrade) no coincide con ninguno de los "
            "resultados esperados. Se requiere atencion del operador."
        )
        raise RuntimeError("Respuesta inesperada de vrmu_util en 'peripheral upgrade'.")

    mark_tross_step_completed("tross_vrmu_upgrade_done")

TROSS_LEDARE_FW_VERSION = "1.8.5"

def _tross_stage_vrmu_fw_version_check(tross_lease):
    """ETAPA 11/13: verifica, via vrmu_util, que la version de firmware del
    Ledare (bloque 'streamz_name: "/flash/fw-version"') haya quedado en la
    version objetivo (por defecto 'Ledare 1.8.5'). Reintenta con espera, ya
    que el cambio de firmware puede seguir aplicandose en segundo plano
    despues de que el comando de upgrade (etapa 10) haya retornado."""
    if is_tross_step_completed("tross_vrmu_fw_version_checked"):
        print("[=] Etapa 'tross_vrmu_fw_version_checked' ya fue ejecutada previamente. Omitiendo...")
        return
    print("--- ETAPA 11/13: Verificar version de firmware (fw-version) ---")

    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    home_dir = f"/home/{sudo_user}"
    fw_version_cmd = (
        f"cd {home_dir} && ./vrmu_util --hostname={tross_lease} --envelope_enabled=false "
        f"| grep -a4 fw-version"
    )
    expected_version_string = f"Ledare {TROSS_LEDARE_FW_VERSION}"
    flash_block_pattern = re.compile(
        r'streamz_name:\s*"/flash/fw-version".*?string_value:\s*"([^"]*)"', re.DOTALL
    )

    FW_VERSION_MAX_WAIT_SECONDS = 300
    FW_VERSION_POLL_SECONDS = 30
    elapsed = 0
    fw_output = ""
    current_version = None
    while True:
        print("[*] Ejecutando vrmu_util para verificar fw-version...")
        fw_output, _ = _run_local_cmd_with_wait(
            fw_version_cmd, max_wait_seconds=120, poll_interval=5,
            label="Verificando fw-version"
        )

        match = flash_block_pattern.search(fw_output)
        current_version = match.group(1) if match else None

        if current_version == expected_version_string:
            print(f'[✓] Version de firmware del Ledare validada correctamente '
                  f'(string_value: "{expected_version_string}").')
            mark_tross_step_completed("tross_vrmu_fw_version_checked")
            return

        if elapsed >= FW_VERSION_MAX_WAIT_SECONDS:
            break

        if current_version:
            print(f"[=] La version de firmware del Ledare todavia es \"{current_version}\" "
                  f"(se espera \"{expected_version_string}\"); el Tross puede seguir aplicando "
                  f"el cambio en segundo plano. Reintentando en {FW_VERSION_POLL_SECONDS}s "
                  f"(maximo {FW_VERSION_MAX_WAIT_SECONDS}s)...")
        else:
            print(f"[!] No se encontro el bloque 'streamz_name: \"/flash/fw-version\"' en la "
                  f"salida. Reintentando en {FW_VERSION_POLL_SECONDS}s "
                  f"(maximo {FW_VERSION_MAX_WAIT_SECONDS}s)...")
        _green_wait(FW_VERSION_POLL_SECONDS, "Esperando a que el Tross termine de aplicar el firmware")
        elapsed += FW_VERSION_POLL_SECONDS

    if current_version:
        print_ascii_fail(
            f'La version de firmware del Ledare quedo en "{current_version}" (se esperaba '
            f'"{expected_version_string}") tras esperar varios minutos despues del upgrade. '
            f"Se requiere atencion del operador."
        )
        raise RuntimeError(
            f'Validacion de fw-version fallo: version actual "{current_version}", '
            f'esperada "{expected_version_string}".'
        )
    else:
        print_ascii_fail(
            "No se pudo encontrar el bloque 'streamz_name: \"/flash/fw-version\"' en la "
            "salida de vrmu_util tras varios intentos."
        )
        raise RuntimeError("No se pudo determinar la version de firmware del Ledare (fw-version).")

def _parse_rectifier_voltages(dc_voltage_output):
    """Extrae pares (device_name, voltage) de cada bloque
    'streamz_name: "/rectifier/dc-voltage"'. El valor relevante es el
    'float_value' con 'units: "volts"' dentro de ese bloque, no el campo de
    "amps" que el contexto de grep arrastra del bloque anterior."""
    pattern = re.compile(
        r'streamz_name:\s*"/rectifier/dc-voltage".*?device_name:\s*"([^"]*)".*?'
        r'units:\s*"volts".*?float_value:\s*([\-0-9.]+)',
        re.DOTALL
    )
    return [(m.group(1), float(m.group(2))) for m in pattern.finditer(dc_voltage_output)]

def _ping_until_up(ip, description, max_wait_seconds=300, poll_interval=10):
    """Hace ping a 'ip' repetidamente hasta obtener respuesta o agotar
    'max_wait_seconds'. Devuelve True/False segun si respondio a tiempo."""
    print(f"[*] Esperando a que {description} ({ip}) responda ping...")
    elapsed = 0
    while True:
        result = subprocess.run(
            f"ping -c 1 -W 2 {ip}", shell=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        if result.returncode == 0:
            print(f"[✓] {description} ({ip}) respondio ping.")
            return True
        if elapsed >= max_wait_seconds:
            return False
        _green_wait(poll_interval, f"Esperando ping de {description} ({ip})")
        elapsed += poll_interval

def _tross_validate_instruments_after_power_cycle():
    """Tras un power-cycle del rack completo, confirma que la cadena de
    equipos volvio a arrancar en orden: Juniper (10.0.0.254), ZPE
    (10.0.0.253) -- la consola del Tross se accede a traves de el -- y por
    ultimo el propio Tross via telnet. Corta con una falla clara si alguno
    no responde a tiempo."""
    print("--- Validando instrumentos tras el power-cycle del rack (Juniper -> ZPE -> Tross) ---")

    if not _ping_until_up("10.0.0.254", "Juniper", max_wait_seconds=300, poll_interval=10):
        print_ascii_fail("El Juniper (10.0.0.254) no respondio ping tras el power-cycle del rack.")
        raise RuntimeError("Validacion de instrumentos fallo: Juniper (10.0.0.254) sin ping.")

    if not _ping_until_up("10.0.0.253", "ZPE", max_wait_seconds=300, poll_interval=10):
        print_ascii_fail("El ZPE (10.0.0.253) no respondio ping tras el power-cycle del rack.")
        raise RuntimeError("Validacion de instrumentos fallo: ZPE (10.0.0.253) sin ping.")

    print("[*] Validando que el Tross haya terminado de bootear (via telnet a traves del ZPE)...")
    child = _open_zpe_console_telnet(7017)
    try:
        _tross_ensure_logged_in(child)
        print("[✓] El Tross boot\u00f3 correctamente y esta accesible via consola.")
    finally:
        _zpe_console_exit(child)

    _green_wait(600, "Esperando 10 minutos tras validar el booteo del Tross (estabilizacion)")

    print("[✓] Validacion de instrumentos completa: Juniper, ZPE y Tross arriba.")

def _measure_rectifier_voltages_with_retry(tross_lease, max_retries=3, retry_wait_seconds=300):
    """Mide el voltaje DC de los rectificadores via vrmu_util. Reintenta
    hasta 'max_retries' veces (con 'retry_wait_seconds' de espera entre
    intentos) si la conexion falla o si todas las lecturas dan 0 -- comun
    justo despues de un power-cycle, mientras el servicio de telemetria del
    Tross todavia esta levantando.

    Si se agotan los reintentos sin lecturas utiles, pregunta al operador
    (y/n) si quiere borrar tross_config.json y reiniciar la configuracion
    desde cero; en cualquier caso, termina el programa con una falla."""
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    home_dir = f"/home/{sudo_user}"
    dc_voltage_cmd = (
        f"cd {home_dir} && ./vrmu_util --hostname={tross_lease} --envelope_enabled=false "
        f"| grep -a4 dc-voltage"
    )

    for intento in range(1, max_retries + 1):
        print(f"[*] Ejecutando vrmu_util para medir el voltaje DC de los rectificadores "
              f"(intento {intento}/{max_retries})...")
        dc_output, _ = _run_local_cmd_with_wait(
            dc_voltage_cmd, max_wait_seconds=60, poll_interval=5,
            label="Verificando dc-voltage"
        )
        readings = _parse_rectifier_voltages(dc_output)
        all_zero = bool(readings) and all(voltage == 0 for _, voltage in readings)

        if readings and not all_zero:
            return readings

        if not readings:
            print(f"[!] No se encontro ninguna lectura de dc-voltage (intento {intento}/{max_retries}). "
                  f"Puede que el servicio de telemetria del Tross todavia este levantando.")
        else:
            print(f"[!] Todas las lecturas de dc-voltage dieron 0 (intento {intento}/{max_retries}).")

        if intento < max_retries:
            _green_wait(retry_wait_seconds,
                        f"Esperando antes del reintento {intento + 1}/{max_retries}")

    _print_red_banner(
        f"No se pudieron obtener lecturas validas de dc-voltage tras {max_retries} intentos "
        f"(con {retry_wait_seconds // 60} minutos de espera entre cada uno).\n"
        "\n"
        "Se recomienda reiniciar la configuracion completa del Tross desde cero."
    )
    respuesta = input(
        "¿Desea borrar el estado del Tross (tross_config.json) y empezar de nuevo? (y/n): "
    ).strip().lower()

    if respuesta == "y":
        print(f"[*] Borrando {TROSS_STATE_FILE} (y su respaldo) para empezar de cero...")
        for path in (TROSS_STATE_FILE, TROSS_STATE_FILE + ".bak"):
            try:
                if os.path.exists(path):
                    os.remove(path)
            except Exception as e:
                print(f"[!] Advertencia: no se pudo borrar '{path}' automaticamente ({e}). "
                      f"Borralo manualmente antes de reintentar.")
        raise RuntimeError(
            "No se obtuvieron lecturas validas de dc-voltage tras varios reintentos. Se borro "
            "el estado del Tross (tross_config.json); hay que iniciar la configuracion del "
            "Tross de nuevo desde cero."
        )

    raise RuntimeError(
        "No se obtuvieron lecturas validas de dc-voltage tras varios reintentos. El estado del "
        "Tross se dejo intacto; se puede volver a correr el script para reintentar sin perder "
        "el progreso ya hecho."
    )

def _tross_stage_voltage_check(tross_lease):
    """ETAPA 12/13: valida que todos los rectificadores del Tross lean por
    encima de 50V DC (streamz '/rectifier/dc-voltage'). La medicion en si
    reintenta ante fallas de conexion o lecturas en 0 (ver
    _measure_rectifier_voltages_with_retry).

    Como la unica recuperacion ante un voltaje genuinamente bajo es un
    power-cycle del rack completo -- que mataria a este mismo proceso --
    la etapa funciona en dos fases:

    Fase 1: si algun rectificador lee <=50V, guarda la bandera
    'tross_voltage_check_awaiting_power_cycle', pide al operador un power
    cycle del rack completo, y termina el programa (sys.exit(0)).

    Fase 2 (proxima corrida, con esa bandera activa): valida primero que
    Juniper, ZPE y Tross hayan vuelto a arrancar
    (_tross_validate_instruments_after_power_cycle) y vuelve a medir. Si
    ahora todos leen >50V, la etapa se completa. Si no, se considera una
    falla irrecuperable: borra tross_config.json y termina con error."""
    if is_tross_step_completed("tross_voltage_check_done"):
        print("[=] Etapa 'tross_voltage_check_done' ya fue ejecutada previamente. Omitiendo...")
        return
    print("--- ETAPA 12/13: Validar voltaje DC de los rectificadores (dc-voltage) ---")

    awaiting_power_cycle = is_tross_step_completed("tross_voltage_check_awaiting_power_cycle")
    if awaiting_power_cycle:
        # Ya se habia pedido el power-cycle del rack completo en una corrida
        # anterior de esta misma etapa. Antes de repetir la medicion de
        # voltaje, hay que confirmar que toda la cadena de equipos volvio a
        # arrancar correctamente.
        _tross_validate_instruments_after_power_cycle()

    readings = _measure_rectifier_voltages_with_retry(tross_lease, max_retries=3, retry_wait_seconds=300)

    print("[*] Lecturas de voltaje DC por rectificador:")
    for device_name, voltage in readings:
        marker = "✓" if voltage > 50 else "✗"
        print(f"    [{marker}] {device_name}: {voltage} V")

    all_ok = all(voltage > 50 for _, voltage in readings)

    if all_ok:
        print("[✓] Todos los rectificadores miden un voltaje DC > 50V.")
        mark_tross_step_completed("tross_voltage_check_done")
        return

    if not awaiting_power_cycle:
        # --- FASE 1: primera vez que vemos un voltaje bajo ---
        mark_tross_step_completed("tross_voltage_check_awaiting_power_cycle")
        _print_yellow_banner(
            "Se detectaron rectificadores con voltaje DC <= 50V (se esperaba > 50V en TODOS).\n"
            "\n"
            "Por favor realice un POWER CYCLE DEL RACK COMPLETO (apague y encienda todo el "
            "rack, no solo el Tross).\n"
            "\n"
            "Una vez que el rack haya terminado de volver a encender, vuelva a correr "
            "gf_provisioning.py: esta validacion de voltaje se repetira automaticamente."
        )
        print("[*] Terminando el programa de forma segura antes del power-cycle del rack...")
        sys.exit(0)

    # --- FASE 2: ya se habia pedido un power-cycle antes, y el voltaje SIGUE bajo ---
    print_ascii_fail(
        "El voltaje DC de los rectificadores sigue <= 50V incluso despues del power-cycle "
        "del rack. Se considera que la configuracion del Tross fallo de forma irrecuperable; "
        "hay que rehacerla desde cero."
    )
    print(f"[*] Borrando {TROSS_STATE_FILE} (y su respaldo) para forzar rehacer todo el "
          f"proceso del Tross desde cero en el proximo intento...")
    for path in (TROSS_STATE_FILE, TROSS_STATE_FILE + ".bak"):
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception as e:
            print(f"[!] Advertencia: no se pudo borrar '{path}' automaticamente ({e}). "
                  f"Borralo manualmente antes de reintentar.")
    raise RuntimeError(
        "Validacion de voltaje DC fallo tras el power-cycle del rack. Se borro el estado del "
        "Tross (tross_config.json); hay que iniciar la configuracion del Tross de nuevo desde cero."
    )

def _tross_stage_voltage_sequence_test(tross_lease):
    """ETAPA 13/13: prueba funcional de los rectificadores. Baja el voltaje
    de salida a 45V durante 15 segundos:

        vrmu_util --api="/api/rectifier/outputsequence"
                   --rectifier_output_sequence="45:100:15"

    (se puede observar el LED de los Jolt100 cambiar de >50V a <50V) y
    confirma, releyendo dc-voltage, que los rectificadores efectivamente
    respondieron: se espera que ahora lean entre 40V y 50V (ni sigan en los
    ~55V de operacion normal -- lo que indicaria que no reaccionaron -- ni
    caigan a 0/sin lectura)."""
    if is_tross_step_completed("tross_voltage_sequence_tested"):
        print("[=] Etapa 'tross_voltage_sequence_tested' ya fue ejecutada previamente. Omitiendo...")
        return
    print("--- ETAPA 13/13: Prueba de secuencia de voltaje (45V/15s) en los rectificadores ---")

    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    home_dir = f"/home/{sudo_user}"
    sequence_cmd = (
        f'cd {home_dir} && ./vrmu_util --hostname={tross_lease} --envelope_enabled=false '
        f'--api="/api/rectifier/outputsequence" --rectifier_output_sequence="45:100:15" 2>&1'
    )
    dc_voltage_cmd = (
        f"cd {home_dir} && ./vrmu_util --hostname={tross_lease} --envelope_enabled=false "
        f"| grep -a4 dc-voltage"
    )

    print("[*] Enviando secuencia de voltaje (45V durante 15s) a los rectificadores...")
    _run_local_cmd_with_wait(
        sequence_cmd, max_wait_seconds=60, poll_interval=5,
        label="Ejecutando outputsequence (45V/15s)"
    )

    print("[*] Verificando que el voltaje DC haya caido al rango esperado (>40V y <50V)...")
    time.sleep(1)

    # En campo se confirmo que la caida de voltaje es breve (aprox. 2-6s,
    # no los 15s que sugiere el nombre del parametro) y que los 23
    # rectificadores no caen ni se recuperan de forma simultanea. Una sola
    # lectura puntual puede caer justo antes de que arranque el dip o
    # cuando algunos ya se estan recuperando. Por eso se sondea varias
    # veces durante la ventana activa y se evalua cada rectificador por su
    # lectura minima observada, no por una coincidencia simultanea entre
    # los 23.
    poll_window_seconds = 8
    poll_interval_seconds = 1
    min_voltage_by_device = {}
    elapsed = 0
    while True:
        dc_output, _ = _run_local_cmd_with_wait(
            dc_voltage_cmd, max_wait_seconds=60, poll_interval=5,
            label=f"Verificando dc-voltage (t={elapsed}s de {poll_window_seconds}s)"
        )
        readings = _parse_rectifier_voltages(dc_output)
        for device_name, voltage in readings:
            previous = min_voltage_by_device.get(device_name)
            if previous is None or voltage < previous:
                min_voltage_by_device[device_name] = voltage
        if elapsed >= poll_window_seconds:
            break
        time.sleep(poll_interval_seconds)
        elapsed += poll_interval_seconds

    if not min_voltage_by_device:
        print_ascii_fail(
            "No se encontro ninguna lectura de dc-voltage tras la secuencia de prueba."
        )
        raise RuntimeError(
            "No se pudieron obtener lecturas de dc-voltage tras la secuencia de voltaje."
        )

    print("[*] Lectura minima de voltaje DC observada por rectificador durante la ventana:")
    for device_name, voltage in min_voltage_by_device.items():
        marker = "✓" if 40 < voltage < 50 else "✗"
        print(f"    [{marker}] {device_name}: {voltage} V")

    all_in_range = all(40 < voltage < 50 for voltage in min_voltage_by_device.values())
    if not all_in_range:
        print_ascii_fail(
            "No todos los rectificadores cayeron al rango esperado (>40V y <50V) tras la "
            "secuencia de prueba. Se requiere atencion del operador."
        )
        raise RuntimeError("La prueba de secuencia de voltaje (45V/15s) fallo.")

    print("[✓] Todos los rectificadores respondieron correctamente a la secuencia de voltaje "
          "(quedaron entre 40V y 50V).")
    mark_tross_step_completed("tross_voltage_sequence_tested")

def _tross_config_attempt():
    """Ejecuta las 13 etapas de TROSS_CONFIG en orden. Cada etapa tiene su
    propia bandera en tross_config.json -- un archivo separado de
    provisioning_state.json para poder rehacer todo el proceso del Tross
    borrando solo ese archivo -- por lo que una corrida interrumpida a
    mitad de camino retoma en la etapa que fallo en vez de repetir todo."""
    print("--- PASO: TROSS_CONFIG - Configuracion automatica del Tross ---")

    state = load_state()
    tross_mac = state.get("config", {}).get("tross_mac")
    if not tross_mac:
        raise RuntimeError(
            "No se encontro 'tross_mac' en el estado. Asegurate de correr "
            "'tross_capture_mac' antes de 'TROSS_CONFIG'."
        )

    _tross_stage_dhcp(tross_mac)
    _tross_stage_flash_uboot()
    _tross_stage_boot_linux()
    _tross_stage_download_imageset()
    _tross_stage_run_imager()
    _tross_stage_bootenv()
    _tross_stage_zpe_eth1()
    _tross_stage_lease(tross_mac)

    tross_lease = load_tross_state().get("config", {}).get("tross_lease")
    if not tross_lease:
        raise RuntimeError(
            "No se encontro 'tross_lease' en el estado tras la etapa de deteccion del lease."
        )

    _tross_stage_vrmu_flash(tross_lease)
    _tross_stage_vrmu_upgrade(tross_lease)
    _tross_stage_vrmu_fw_version_check(tross_lease)
    _tross_stage_voltage_check(tross_lease)
    _tross_stage_voltage_sequence_test(tross_lease)

    _print_green_banner("CONFIGURACION DEL TROSS (TROSS_CONFIG) COMPLETADA EXITOSAMENTE.")
    mark_tross_step_completed("TROSS_CONFIG")

def download_python_tools():
    if is_step_completed("download_python_tools"):
        print("[=] Paso 'download_python_tools' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO: Descarga de Herramientas Python por SCP ---")
    
    remote_host = "172.24.125.174"
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    remote_user = sudo_user
    
    files_to_download = [
        "dhcpd.py",
        "UUT_test_case.py",
        "share.py",
        "reboot.py",
        "U22Tocinos"
    ]
    
    destination_dir = "."
    
    for filename in files_to_download:
        remote_path = f"{remote_user}@{remote_host}:/home/{remote_user}/{filename}"
        cmd = f"scp {remote_path} {destination_dir}/"

        def _download_once(filename=filename, cmd=cmd):
            print(f"[*] Descargando {filename} por SCP...")
            print(f"[CMD Interactive] {cmd}")

            child = _spawn_bash(cmd, encoding="utf-8", timeout=None)

            class PexpectLogger:
                def write(self, text):
                    sys.stdout.write(text)
                    sys.stdout.flush()
                def flush(self):
                    sys.stdout.flush()

            child.logfile_read = PexpectLogger()

            while True:
                idx = child.expect([
                    r"Are you sure you want to continue connecting",
                    r"password:",
                    pexpect.EOF
                ], timeout=None)

                if idx == 0:
                    print("\n[*] Detectado prompt de huella SSH. Enviando 'yes'...")
                    child.sendline("yes")
                elif idx == 1:
                    print("\n[*] Ingresando contraseña para SCP...")
                    child.sendline(SUDO_PASSWORD)
                elif idx == 2:
                    break

            child.close()

            if child.exitstatus != 0:
                raise RuntimeError(f"Error descargando {filename} por SCP (Exit code: {child.exitstatus})")

        try:
            _retry_download(_download_once, f"descarga de {filename} por SCP")
        except RuntimeError:
            print_ascii_fail(f"No se pudo descargar {filename} por SCP tras varios intentos.")
            raise

    print("[✓] Todas las herramientas fueron descargadas exitosamente.")
    mark_step_completed("download_python_tools")

def fix_chrome():
    if is_step_completed("fix_chrome"):
        print("[=] Paso 'fix_chrome' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO: Eliminación y Reinstalación Limpia de Google Chrome ---")

    print("[*] Eliminando y purgando Google Chrome...")
    if _installed_pkg_version("google-chrome-stable"):
        apt_local("purge google-chrome-stable")
    else:
        print("[=] google-chrome-stable no esta instalado; no hay nada que purgar.")
    apt_local("autoremove")
    apt_local("clean")

    print("[*] Limpiando archivos de configuración residuales y llaves GPG antiguas...")
    run_command("sudo rm -f /etc/apt/trusted.gpg.d/google-chrome.gpg", check=False)
    run_command("sudo rm -f /etc/apt/sources.list.d/google-chrome.list", check=False)
    run_command("sudo rm -rf ~/.config/google-chrome", check=False)
    run_command("sudo rm -rf ~/.cache/google-chrome", check=False)

    print("[*] Descargando e instalando nuevamente la llave GPG oficial de Google...")
    install_google_signing_key(GOOGLE_CHROME_TRUSTED_GPG, dearmor=True, fatal=True)

    print("[*] Configurando el repositorio oficial de Google Chrome...")
    repo_cmd = 'echo "deb [arch=amd64] http://dl.google.com/linux/chrome/deb/ stable main" | sudo tee /etc/apt/sources.list.d/google-chrome.list'
    run_interactive(repo_cmd)

    print("[*] Actualizando listas de paquetes de apt e instalando Google Chrome Stable...")
    apt_install(["google-chrome-stable"])

    print("[✓] Google Chrome ha sido eliminado y reinstalado exitosamente.")
    mark_step_completed("fix_chrome")

# Chrome Remote Desktop: la version que el playbook pide (y la ultima del
# repo de Google) depende de librerias '*t64' que solo existen en Ubuntu
# 24.04+, por lo que en 22.04 (jammy) falla con "unmet dependencies".
# Si el repo no ofrece ninguna version instalable en este sistema, puedes
# poner aqui la URL de un .deb compatible con 22.04 y se instalara desde ahi.
CRD_PACKAGE = "chrome-remote-desktop"
CRD_DEB_URL_OVERRIDE = None
GOOGLE_KEYRING = "/etc/apt/keyrings/google-linux.asc"
# Misma linea (mismas opciones) que agrega el playbook, para que apt no
# marque "Conflicting values set for option Signed-By".
CRD_REPO_LINE = (
    f"deb [arch=amd64 signed-by={GOOGLE_KEYRING}] "
    "http://dl.google.com/linux/chrome-remote-desktop/deb/ stable main"
)
CRD_LIST_FILE = "/etc/apt/sources.list.d/chrome-remote-desktop.list"


def _installed_pkg_version(pkg):
    """Version instalada de 'pkg' o None si no esta instalado."""
    res = subprocess.run(["dpkg-query", "-W", "-f=${Status}|${Version}", pkg],
                         capture_output=True, text=True)
    if res.returncode != 0 or "|" not in res.stdout:
        return None
    status, version = res.stdout.split("|", 1)
    # El 3er campo es el estado real ('installed'); el 1ro puede ser
    # 'install' o 'hold' (tras 'apt-mark hold'), y ambos estan instalados.
    fields = status.split()
    return version.strip() if len(fields) == 3 and fields[2] == "installed" else None


def _apt_candidate_versions(pkg):
    """Versiones disponibles de 'pkg' en los repos, de la mas nueva a la
    mas vieja (segun 'apt-cache madison')."""
    res = subprocess.run(["apt-cache", "madison", pkg], capture_output=True, text=True)
    versions = []
    for line in res.stdout.splitlines():
        parts = [p.strip() for p in line.split("|")]
        if len(parts) >= 2 and parts[1] and parts[1] not in versions:
            versions.append(parts[1])
    return versions


def _pick_installable_version(pkg, versions):
    """Simula ('apt-get install -s') cada version y devuelve la primera que
    se puede instalar con las dependencias de este Ubuntu, o None."""
    for v in versions:
        sim = subprocess.run(["sudo", "apt-get", "install", "-s", "-y", f"{pkg}={v}"],
                             capture_output=True, text=True)
        if sim.returncode == 0:
            print(f"[✓] {pkg}={v} es instalable en este sistema.")
            return v
        print(f"[!] {pkg}={v} no es instalable aqui (dependencias no disponibles).")
    return None


def _ensure_crd_repo():
    """Llave de Google + repo de Chrome Remote Desktop (si aun no estan)."""
    # Un archivo vacio (de una descarga fallida con la version anterior del
    # script) cuenta como "no existe".
    if not os.path.exists(GOOGLE_KEYRING) or os.path.getsize(GOOGLE_KEYRING) == 0:
        print("[*] Descargando la llave de Google para el repo de Chrome Remote Desktop...")
        run_interactive("sudo install -d -m 0755 /etc/apt/keyrings")
        install_google_signing_key(
            GOOGLE_KEYRING, dearmor=False, fatal=True,
            description="descarga de llave GPG de Google (Chrome Remote Desktop)",
        )

    already = subprocess.run(
        "grep -rls 'chrome-remote-desktop/deb' /etc/apt/sources.list /etc/apt/sources.list.d/",
        shell=True, capture_output=True, text=True,
    ).stdout.strip()
    if already:
        print(f"[=] Repo de Chrome Remote Desktop ya configurado ({already.splitlines()[0]}).")
        return
    print("[*] Agregando el repo de Chrome Remote Desktop...")
    run_interactive(f'echo "{CRD_REPO_LINE}" | sudo tee {CRD_LIST_FILE}')


def _dedupe_crd_sources():
    """El paquete chrome-remote-desktop crea su propio
    google-chrome-remote-desktop.list. Si existe, se borra el que agrega
    este script (CRD_LIST_FILE) para que apt no avise que el repo esta
    'configured multiple times'."""
    if not os.path.exists(CRD_LIST_FILE):
        return
    others = subprocess.run(
        "grep -ls 'chrome-remote-desktop/deb' /etc/apt/sources.list.d/*.list",
        shell=True, capture_output=True, text=True,
    ).stdout.split()
    if any(o != CRD_LIST_FILE for o in others):
        print(f"[*] Quitando {CRD_LIST_FILE}: el repo de Chrome Remote Desktop ya esta en "
              f"{', '.join(o for o in others if o != CRD_LIST_FILE)}.")
        run_command(f"sudo rm -f {CRD_LIST_FILE}", check=False)


def _print_playbook_crd_task():
    """Deja en el log como define el playbook la tarea de Chrome/CRD, para
    poder diagnosticar si vuelve a fallar en Ansible."""
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    yml = (f"/home/{sudo_user}/lego-infra/lego_setup/lego_abmx_test_server/"
           "install_packages_part2.yml")
    if not os.path.exists(yml):
        return
    try:
        with open(yml, encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return
    for i, line in enumerate(lines):
        if "Install Google Chrome and Chrome Remote Desktop" in line:
            print(f"[*] Definicion de la tarea en {yml} (para diagnostico):")
            for n, l in enumerate(lines[i:i + 20], start=i + 1):
                print(f"    {n:4d}| {l.rstrip()}")
            return


def fix_chrome_remote_desktop():
    """Instala a mano Google Chrome y Chrome Remote Desktop ANTES del
    playbook de Ansible.

    El playbook intenta instalar una version de chrome-remote-desktop
    compilada para Ubuntu 24.04 (depende de libatk1.0-0t64, libglib2.0-0t64,
    libgtk-3-0t64, etc.) y en Ubuntu 22.04 falla con 'unmet dependencies'.
    Aqui se elige automaticamente la version mas nueva que SI se puede
    instalar en este sistema, se instala y se congela con 'apt-mark hold'
    para que ni el dist-upgrade ni otras llamadas a apt la reemplacen por
    una version incompatible.
    """
    if is_step_completed("fix_chrome_remote_desktop"):
        print("[=] Paso 'fix_chrome_remote_desktop' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO: Instalacion manual de Google Chrome y Chrome Remote Desktop ---")

    _dedupe_crd_sources()
    installed = _installed_pkg_version(CRD_PACKAGE)
    if installed:
        print(f"[=] {CRD_PACKAGE} ya esta instalado (version {installed}).")
    else:
        _ensure_crd_repo()
        apt_update()

        if not _installed_pkg_version("google-chrome-stable"):
            apt_install(["google-chrome-stable"], update=False)

        versions = _apt_candidate_versions(CRD_PACKAGE)
        print(f"[*] Versiones de {CRD_PACKAGE} en el repo: {', '.join(versions) or '(ninguna)'}")
        chosen = _pick_installable_version(CRD_PACKAGE, versions)

        if chosen:
            apt_install([f"{CRD_PACKAGE}={chosen}"], update=False)
        elif CRD_DEB_URL_OVERRIDE:
            deb_path = "/tmp/chrome-remote-desktop_override_amd64.deb"
            print(f"[*] Ninguna version del repo es compatible. Usando el .deb de {CRD_DEB_URL_OVERRIDE}...")
            _retry_download(
                lambda: run_command(f"wget -q -O {deb_path} '{CRD_DEB_URL_OVERRIDE}'"),
                "descarga del .deb de Chrome Remote Desktop",
            )
            apt_install([deb_path], update=False)
        else:
            print_ascii_fail("Ninguna version de chrome-remote-desktop es compatible con este Ubuntu.")
            raise RuntimeError(
                f"El repo de Google solo ofrece {CRD_PACKAGE} {', '.join(versions) or '(ninguna)'} "
                f"y ninguna se puede instalar en este Ubuntu (requieren librerias *t64 de Ubuntu "
                f"24.04). Pon en CRD_DEB_URL_OVERRIDE la URL de un .deb compatible con 22.04 y "
                f"vuelve a correr el script."
            )
        installed = _installed_pkg_version(CRD_PACKAGE)
        if not installed:
            raise RuntimeError(f"{CRD_PACKAGE} no quedo instalado tras la instalacion manual.")
        print(f"[✓] {CRD_PACKAGE} {installed} instalado.")

    print(f"[*] Congelando {CRD_PACKAGE} {installed} (apt-mark hold)...")
    run_interactive(f"sudo apt-mark hold {CRD_PACKAGE}")
    _dedupe_crd_sources()

    _print_playbook_crd_task()
    mark_step_completed("fix_chrome_remote_desktop", {"chrome_remote_desktop_version": installed})


def _flush_log_to_disk():
    """Fuerza flush + fsync del archivo de log a disco SIN cerrarlo, para no
    romper los print() posteriores (sys.stdout/sys.stderr siguen redirigidos
    al DualLogger). A diferencia de log_final_summary()/logger_instance.close(),
    esta funcion es segura de llamar en medio de la ejecucion."""
    try:
        logger_instance.logfile.flush()
        os.fsync(logger_instance.logfile.fileno())
    except Exception as e:
        print(f"[!] Advertencia: no se pudo forzar el fsync del log ({e}).")

def _force_reboot():
    """Fuerza el reinicio del sistema de forma robusta, con multiples
    fallbacks. Como el equipo puede empezar a apagarse a mitad de la
    ejecucion (dejando la sesion/pipe inestable), NINGUNA excepcion de un
    intento detiene el flujo: se pasa directamente al siguiente metodo.
    Solo se lanza RuntimeError si absolutamente todos los intentos fallan."""

    # --- Intento 1: reboot interactivo via pexpect (maneja prompt de sudo) ---
    reboot_cmd = "sudo reboot"
    print(f"[CMD Interactive] {reboot_cmd}")
    try:
        child = _spawn_bash(reboot_cmd, encoding="utf-8", timeout=30)
        child.logfile_read = sys.stdout
        idx = child.expect([
            r"\[sudo\] password for .*:?",
            r"[pP]assword:",
            pexpect.EOF,
            pexpect.TIMEOUT
        ], timeout=30)
        if idx in (0, 1):
            child.sendline(SUDO_PASSWORD)
            child.expect([pexpect.EOF, pexpect.TIMEOUT], timeout=30)
        child.close(force=True)
        print("[✓] Comando de reinicio enviado correctamente (pexpect).")
        return
    except Exception as e:
        print(f"[!] El reinicio via pexpect fallo o la sesion se volvio inestable: {e}")

    # --- Intento 2: fallback directo por subprocess con password pipeada ---
    print("[*] Reintentando el reinicio via fallback (subprocess + sudo -S)...")
    try:
        _sudo_with_password(["reboot"], timeout=30)
        print("[✓] Comando de reinicio enviado correctamente (fallback subprocess).")
        return
    except Exception as e:
        print(f"[!] El fallback por subprocess tambien fallo: {e}")

    # --- Intento 3: ultimo recurso, reboot forzado (reboot -f) ---
    print("[*] Ultimo recurso: forzando el reinicio con 'reboot -f'...")
    try:
        _sudo_with_password(["reboot", "-f"], timeout=30)
        print("[✓] Comando de reinicio forzado enviado correctamente ('reboot -f').")
        return
    except Exception as e:
        print_ascii_fail()
        raise RuntimeError(f"No se pudo forzar el reinicio del sistema por ningun metodo: {e}")

def end_config_reboot():
    if is_step_completed("end_config_reboot"):
        print("[=] Paso 'end_config_reboot' ya fue ejecutado previamente. Omitiendo...")
        return

    GREEN = "\033[92m"
    RESET = "\033[0m"

    state = load_state()
    flags = state.get("flags", {})
    completed_steps = [k for k, v in flags.items() if v]

    tross_flags = load_tross_state().get("flags", {})
    completed_steps += [k for k, v in tross_flags.items() if v]

    print(f"\n{GREEN}{'='*60}")
    print("           CONFIGURACION TERMINADA EXITOSAMENTE           ")
    print(f"{'='*60}{RESET}")
    
    print(f"{GREEN}[+] Pasos completados ({len(completed_steps)}):{RESET}")
    for step in completed_steps:
        print(f"{GREEN}    - {step}{RESET}")
    print(f"{GREEN}    - end_config_reboot (En proceso...){RESET}")
    print(f"{GREEN}{'='*60}\n{RESET}")

    mark_step_completed("end_config_reboot")

    # El reboot ahora es OPCIONAL: se recomienda, pero el operador puede
    # elegir saltarlo (por ejemplo para seguir directo con la configuracion
    # de Juniper/ZPE/Tross en la misma corrida, sin cortar el proceso). Se
    # da una ventana de 5 minutos: si se presiona ENTER durante ese tiempo,
    # se OMITE el reboot y el script continua normalmente; si se agotan los
    # 5 minutos sin input, se procede con el reboot recomendado (comportamiento
    # por defecto, para no dejar el rack en un estado a medio configurar por
    # un operador que se distrajo).
    timeout = 300
    print(f"\nSe RECOMIENDA reiniciar el sistema ahora antes de continuar.")
    print(f"El sistema se reiniciara automaticamente en {timeout // 60} minutos si no se hace nada.")
    print("Presiona [ENTER] en cualquier momento para CONTINUAR SIN REINICIAR...")

    start_wait = time.time()
    skip_reboot = False
    while (time.time() - start_wait) < timeout:
        remaining = int(timeout - (time.time() - start_wait))
        mins, secs = divmod(remaining, 60)
        sys.stdout.write(
            f"\rReinicio recomendado en {mins}m {secs:02d}s... "
            f"(Presiona ENTER para continuar SIN reiniciar): "
        )
        sys.stdout.flush()

        rlist, _, _ = select.select([sys.stdin], [], [], 1.0)
        if rlist:
            sys.stdin.readline()
            skip_reboot = True
            break

    if skip_reboot:
        print("\n\n[*] Se omitio el reboot recomendado. Continuando sin reiniciar...")
        return

    # Se hace flush sin cerrar el log (sys.stdout sigue redirigido al
    # DualLogger); el cierre definitivo queda como ultimo paso, ya con el
    # reinicio en curso.
    # El reboot puede matar el proceso antes de que corra atexit: se guarda
    # aqui el tiempo total acumulado para no perder esta corrida.
    total = record_total_elapsed_time()
    if total is not None:
        print(f"[*] Tiempo total acumulado guardado en {STATE_FILE}: {_format_duration(total)}")

    print("\n\n[*] Forzando el flush del log a disco (sin cerrarlo) antes del reboot...")
    _flush_log_to_disk()

    print("[*] Forzando el reinicio del sistema...")
    _force_reboot()

    print("[*] Cerrando el log de ejecucion...")
    log_final_summary()

# ==============================================================================
# PASO FINAL: dhcpd.conf / dhcpd6.conf con las MACs de Izumis, ZPE y Tross
# ==============================================================================
IZUMI_MAX_HOSTS = 16
IBOOT_MAC = "00:0D:AD:04:92:28"


def _normalize_mac(raw):
    """'9898FBCADAB2', '98-98-fb-ca-da-b2' o '98:98:FB:CA:DA:B2' ->
    '98:98:FB:CA:DA:B2'. Devuelve None si no es una MAC valida."""
    clean = re.sub(r"[^0-9A-Fa-f]", "", raw or "").upper()
    if len(clean) != 12:
        return None
    return ":".join(clean[i:i + 2] for i in range(0, 12, 2))


def _resolve_izumi_mac_file(name):
    """Busca el archivo con el nombre dado en el directorio actual, en el
    home del usuario y junto a este script."""
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    candidates = [name,
                  os.path.join(f"/home/{sudo_user}", name),
                  os.path.join(os.path.dirname(os.path.abspath(__file__)), name)]
    for path in candidates:
        if os.path.isfile(os.path.expanduser(path)):
            return os.path.abspath(os.path.expanduser(path))
    return None


def _read_izumi_macs(path):
    """Lee las MACs de las Izumis (una por linea). Si el archivo trae bloques
    'zpe'/'tross' (formato de dhcpd.py) se devuelven aparte, para usarlos
    solo si el estado no tiene esas MACs."""
    with open(path, "r", encoding="utf-8") as f:
        lines = [l.strip() for l in f if l.strip() and not l.strip().startswith("#")]

    izumi, extra, invalid = [], {}, []
    i = 0
    while i < len(lines):
        label = lines[i].lower()
        if label in ("zpe", "tross") and i + 1 < len(lines):
            extra[label] = _normalize_mac(lines[i + 1])
            i += 2
            continue
        mac = _normalize_mac(lines[i])
        (izumi if mac else invalid).append(mac or lines[i])
        i += 1
    return izumi, extra, invalid


def _build_dhcpd_conf(izumi_macs, zpe_mac, tross_mac):
    """dhcpd.conf (IPv4). Las Izumis llevan +3 hex en el ultimo octeto."""
    hosts = [
        f"host izumi-{idx} {{ hardware ethernet {_mac_plus_offset(mac, 3).upper()}; "
        f"fixed-address 10.0.0.{idx}; }}"
        for idx, mac in enumerate(izumi_macs, start=1)
    ]
    hosts.append("host rj45-switch { hardware ethernet 00:00:00:00:00:00; fixed-address 10.0.0.249; }")

    return (
        "# BEGIN ANSIBLE MANAGED BLOCK\n"
        "ddns-update-style none;\n"
        "ignore client-updates;\n"
        "allow booting;\n"
        "allow bootp;\n"
        "ddns-updates off;\n"
        "default-lease-time 6000;\n"
        "max-lease-time 7200;\n"
        "authoritative;\n"
        "subnet 10.0.0.0 netmask 255.255.0.0 {\n"
        "  option subnet-mask 255.255.0.0;\n"
        "  option routers 10.0.0.254;\n"
        "  option broadcast-address 10.0.255.255;\n"
        "  next-server 10.0.0.254;\n"
        "\n"
        "  # use the http link for ovss image\n"
        "  # filename \"http://10.0.0.254:8001/izumi/ipxe.cfg\";\n"
        "\n"
        "  # use the pxelinux loader for nodeOs image using tftp\n"
        "  # filename \"pxelinux.0\";\n"
        "\n"
        "  # use pxelinux loader for nodeOs image using httpfileserverd\n"
        "  filename \"http://10.0.0.254:8001/pxelinux.0\";\n"
        "}\n"
        + "\n".join(hosts) + "\n"
        "\n"
        "# NOTE #\n"
        "# *** DO NOT PUT MANUAL ENTRIES INSIDE THIS ANSIBLE BLOCK!!! ***\n"
        "# All manual entries should be outside the block to be preserved!\n"
        "# END ANSIBLE MANAGED BLOCK\n"
        f"host zpe {{ hardware ethernet {zpe_mac}; fixed-address 10.0.0.253; }}\n"
        f"host iboot {{ hardware ethernet {IBOOT_MAC}; fixed-address 10.0.0.250; }}\n"
        f"host tross {{ hardware ethernet {tross_mac}; fixed-address 10.0.0.251; }}\n"
    )


def _build_dhcpd6_conf(izumi_macs):
    """dhcpd6.conf (IPv6). client-id con la MAC SIN modificar."""
    hosts = []
    for idx, mac in enumerate(izumi_macs, start=1):
        hosts.append(
            f"host diorite-{idx} {{\n"
            f"host-identifier option dhcp6.client-id 00:03:00:01:{mac};\n"
            f"log(info, \"DHCPv6 - Found Diorite-{idx} client...\");\n"
            f"fixed-address6 fd00::{9 + idx:X};\n"
            "}"
        )
    return (
        "# BEGIN ANSIBLE MANAGED BLOCK\n"
        "ddns-update-style none;\n"
        "ignore client-updates;\n"
        "allow booting;\n"
        "allow bootp;\n"
        "ddns-updates off;\n"
        "default-lease-time 6000;\n"
        "max-lease-time 7200;\n"
        "authoritative;\n"
        "option domain-search-list code 119 = text;\n"
        "option dhcp6.bootfile-url code 59 = string;\n"
        "option dhcp6.name-servers fd00::9;\n"
        "\n"
        "subnet6 fd00::/64 {\n"
        "range6 fd00::11 fd00::FF;\n"
        "option dhcp6.bootfile-url \"http://[fd00::9]:8001/diorite/ipxe.cfg\";\n"
        "log(info, \"DHCPv6 - Found other ipv6 client...\");\n"
        "\n"
        "# To assign a fixed address to diorite.\n"
        + "\n".join(hosts) +
        "\n}\n# END ANSIBLE MANAGED BLOCK\n"
    )


def izumi_dhcp_config():
    """Paso final: genera dhcpd.conf y dhcpd6.conf con las MACs de las
    Izumis (leidas de un archivo cuyo nombre da el operador) y las del ZPE
    y el Tross ya obtenidas en pasos anteriores (zpe_config y
    tross_capture_mac), los mueve a /etc/dhcp/ y reinicia
    isc-dhcp-server e isc-dhcp-server6."""
    if is_step_completed("izumi_dhcp_config"):
        print("[=] Paso 'izumi_dhcp_config' ya fue ejecutado previamente. Omitiendo...")
        return

    print("--- PASO: dhcpd.conf / dhcpd6.conf con MACs de Izumis, ZPE y Tross ---")

    config = load_state().get("config", {})
    zpe_mac = _normalize_mac(config.get("zpe_mac"))
    tross_mac = _normalize_mac(config.get("tross_mac"))

    # 1) Archivo con las MACs de las Izumis
    while True:
        name = input("Nombre del archivo con las MACs de las Izumis: ").strip()
        if not name:
            continue
        path = _resolve_izumi_mac_file(name)
        if path:
            break
        print(f"[!] No se encontro '{name}' (se busco en el directorio actual, en el home "
              f"y junto al script). Intenta de nuevo.")

    izumi_macs, extra, invalid = _read_izumi_macs(path)
    print(f"[*] Archivo: {path}")
    for bad in invalid:
        print(f"[!] Linea ignorada (no es una MAC valida): {bad}")
    if not izumi_macs:
        print_ascii_fail("El archivo no tiene MACs de Izumis validas.")
        raise RuntimeError(f"No se encontraron MACs de Izumis validas en {path}.")
    if len(izumi_macs) > IZUMI_MAX_HOSTS:
        print(f"[!] El archivo trae {len(izumi_macs)} MACs; solo se usan las primeras "
              f"{IZUMI_MAX_HOSTS}.")
        izumi_macs = izumi_macs[:IZUMI_MAX_HOSTS]

    # 2) MACs del ZPE y del Tross (del estado; el archivo solo como respaldo)
    zpe_mac = zpe_mac or extra.get("zpe")
    tross_mac = tross_mac or extra.get("tross")
    missing = [n for n, m in (("ZPE (zpe_config)", zpe_mac),
                              ("Tross (tross_capture_mac)", tross_mac)) if not m]
    if missing:
        print_ascii_fail("Faltan MACs para generar dhcpd.conf.")
        raise RuntimeError(f"No se encontro la MAC de: {', '.join(missing)}. Corre esos pasos "
                           f"antes o agrega 'zpe'/'tross' y su MAC al archivo de Izumis.")

    print(f"[+] MAC ZPE:   {zpe_mac}")
    print(f"[+] MAC Tross: {tross_mac}")
    for idx, mac in enumerate(izumi_macs, start=1):
        print(f"[+] Izumi-{idx}: {mac} (dhcpd.conf: {_mac_plus_offset(mac, 3).upper()})")

    # 3) Generar los archivos en el home y moverlos a /etc/dhcp/
    sudo_user = os.environ.get('SUDO_USER', 'testusr')
    home_dir = f"/home/{sudo_user}"
    files = {
        "dhcpd.conf": _build_dhcpd_conf(izumi_macs, zpe_mac, tross_mac),
        "dhcpd6.conf": _build_dhcpd6_conf(izumi_macs),
    }
    _activate_sudo()
    for name, content in files.items():
        local = os.path.join(home_dir, name)
        with open(local, "w", encoding="utf-8") as f:
            f.write(content)
        print(f"[✓] {local} generado.")
        dest = f"/etc/dhcp/{name}"
        if os.path.exists(dest):
            run_command(f"sudo cp -p {dest} {dest}.bak")
            print(f"[*] Respaldo del anterior: {dest}.bak")
        run_command(f"sudo mv {local} {dest}")
        print(f"[✓] {name} movido a {dest}.")

    # 4) Reiniciar isc-dhcp-server e isc-dhcp-server6
    _restart_dhcp_services(fatal=True)

    mark_step_completed("izumi_dhcp_config", {
        "izumi_mac_file": path,
        "izumi_macs": izumi_macs,
    })


def main():
    # 1) Credenciales (solo se piden la primera vez) y sudo activado
    #    automaticamente, antes de cualquier otro paso.
    ensure_credentials()
    print("[*] Activando sudo de forma automatica...")
    if _activate_sudo():
        print("[✓] Sudo activado correctamente.")
    else:
        print("[!] No se pudo confirmar la activacion inicial de sudo.")
    # 2) Mantener sudo vivo durante toda la ejecucion.
    start_sudo_keepalive()
    # 3) Si una corrida anterior dejo sources.list en un mirror alterno,
    #    volver a los sources default antes de cualquier paso (incluidos los
    #    scripts externos que corren apt por su cuenta).
    try:
        restore_default_apt_sources()
    except Exception as e:
        print(f"[!] Advertencia: no se pudo revisar/restaurar sources.list ({e}).")
    # 4) Que unattended-upgrades no tome el lock de apt a mitad del provisioning.
    pause_apt_background_jobs()

    set_ID()
    set_network()
    gitconfig_cookie()
    flex_tag()
    run_security_patch()
    validate_and_lego_setup()
    #setup_nomachine_yaml()
    ensure_dhcp()
    fix_chrome()
    fix_chrome_remote_desktop()
    ensure_test_interface()
    run_ansible_playbook()
    provisional_dhcp()
    network_plan()
    force_test_network_selection()
    reinstall_goss()
    get_dvc()
    run_final_abmx_config()
    create_networkmanager_symlink()
    download_python_tools()
    end_config_reboot()
    juniper_config()
    download_lego_zpe_console_server()
    zpe_config()
    lego_config_zpe_allports()
    ping_instruments()
    vrmu_util_config()
    tross_capture_mac()
    TROSS_CONFIG()
    izumi_dhcp_config()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[!] Ejecucion interrumpida por el usuario (Ctrl+C). "
              "El progreso ya registrado se conserva; vuelve a correr el script para continuar.")
        sys.exit(130)
    except Exception as e:
        print(f"\n[✗] {e}")
        import traceback
        traceback.print_exc()
        sys.exit(1)
