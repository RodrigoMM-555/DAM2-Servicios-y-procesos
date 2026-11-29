"""
servidor.py · Órbita
--------------------
Lanza el motor C++/OpenMP como PROCESO HIJO y hace de puente con el navegador.

    navegador ──HTTP──▶ servidor.py ──stdin (texto)──▶ motor (orbita)
    navegador ◀─MJPEG── servidor.py ◀─stdout (binario)── motor

Procesos e hilos que intervienen:
  - Proceso padre (este): servidor HTTP con un hilo por petición.
      · hilo "lector-motor": lee frames y estadísticas de la tubería stdout.
      · hilo "monitor": cada segundo lee /proc/<pid> del hijo (CPU, memoria,
        hilos), como haría `top -H`.
      · hilo "benchmark": cuando se pide, congela el motor con SIGSTOP, lanza
        OTRO proceso (orbita --bench), recoge resultados y reanuda con SIGCONT.
  - Proceso hijo (motor): N hilos OpenMP + un hilo que lee comandos de stdin.

Uso:
    python3 servidor.py                 (http://localhost:8000)
    python3 servidor.py --puerto 8080 --host 0.0.0.0
"""

import argparse
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CARPETA = Path(__file__).resolve().parent
CARPETA_WEB = CARPETA / "web"
FUENTE = CARPETA / "motor" / "orbita.cpp"
BINARIO = CARPETA / "motor" / "orbita"
HZ = os.sysconf("SC_CLK_TCK")          # "ticks" de CPU por segundo en /proc

# Comandos que se aceptan del navegador y cómo validar su valor.
# Nunca se reenvía al motor nada que no esté aquí.
COMANDOS = {
    "hilos": int, "particulas": int, "dt": float, "inclinacion": float,
    "zoom": float, "brillo": float, "calidad": int, "fps": int,
    "pausa": int, "escena": ("saturno", "galaxia"),
    "reparto": ("static", "dynamic", "guided"), "reiniciar": None,
}


def log(texto):
    hilo = threading.current_thread().name
    print(f"{datetime.now():%H:%M:%S} [{hilo:<12}] {texto}", flush=True)


# ---------------------------------------------------------------- compilar

def compilar(forzar=False):
    """Compila el motor si no existe o si el .cpp es más nuevo."""
    if not forzar and BINARIO.exists() and BINARIO.stat().st_mtime >= FUENTE.stat().st_mtime:
        return
    if not shutil.which("g++") or not shutil.which("pkg-config"):
        sys.exit("Falta g++ o pkg-config. Instala: sudo apt install build-essential pkg-config libopencv-dev")
    banderas = subprocess.run(["pkg-config", "--cflags", "--libs", "opencv4"],
                              capture_output=True, text=True)
    if banderas.returncode != 0:
        sys.exit("No se encuentra OpenCV 4. Instala: sudo apt install libopencv-dev")
    orden = ["g++", "-O3", "-march=native", "-fopenmp", str(FUENTE), "-o", str(BINARIO),
             *banderas.stdout.split()]
    log("Compilando el motor: " + " ".join(orden[:5]) + " ...")
    resultado = subprocess.run(orden)
    if resultado.returncode != 0:
        sys.exit("Error al compilar el motor.")
    log("Motor compilado.")


# ---------------------------------------------------------------- eventos (SSE)

class Eventos:
    """Publicación-suscripción muy simple: cada navegador conectado a
    /eventos tiene su propia cola. Si un navegador va lento y su cola se
    llena, se descartan sus mensajes en vez de frenar a los demás."""

    def __init__(self):
        self.colas = set()
        self.cerrojo = threading.Lock()

    def suscribir(self):
        cola = queue.Queue(maxsize=50)
        with self.cerrojo:
            self.colas.add(cola)
        return cola

    def baja(self, cola):
        with self.cerrojo:
            self.colas.discard(cola)

    def publicar(self, tipo, datos):
        mensaje = f"event: {tipo}\ndata: {json.dumps(datos, separators=(',', ':'))}\n\n".encode()
        with self.cerrojo:
            colas = list(self.colas)
        for cola in colas:
            try:
                cola.put_nowait(mensaje)
            except queue.Full:
                pass


# ---------------------------------------------------------------- motor

class Motor:
    """Gestiona el proceso hijo: lo arranca, lee su salida, le manda
    comandos y lo vuelve a arrancar si muere."""

    def __init__(self, eventos):
        self.eventos = eventos
        self.proceso = None
        self.cerrojo_stdin = threading.Lock()
        self.cond = threading.Condition()     # avisa de frame nuevo a los /stream
        self.frame = None
        self.secuencia = 0
        self.estado = {}
        self.ajustes = {}       # últimos comandos, para reaplicarlos si se reinicia
        self.congelado = False
        self.parar = False

    # -- ciclo de vida

    def arrancar(self):
        self.proceso = subprocess.Popen(
            [str(BINARIO), "--stdio"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        log(f"Motor arrancado, PID {self.proceso.pid}")
        for nombre, valor in self.ajustes.items():
            self._escribir(f"{nombre} {valor}")
        threading.Thread(target=self._leer, args=(self.proceso,),
                         name="lector-motor", daemon=True).start()

    def detener(self):
        self.parar = True
        if self.proceso and self.proceso.poll() is None:
            if self.congelado:
                os.kill(self.proceso.pid, signal.SIGCONT)
            self._escribir("salir")
            try:
                self.proceso.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proceso.kill()

    @property
    def pid(self):
        return self.proceso.pid if self.proceso else None

    # -- lectura de la tubería stdout

    @staticmethod
    def _leer_exacto(tuberia, n):
        datos = bytearray()
        while len(datos) < n:
            bloque = tuberia.read(n - len(datos))
            if not bloque:
                raise EOFError
            datos.extend(bloque)
        return bytes(datos)

    def _leer(self, proceso):
        """Hilo lector: tipo (1 byte) + longitud (4 bytes) + datos."""
        try:
            while True:
                cabecera = self._leer_exacto(proceso.stdout, 5)
                tipo, longitud = cabecera[:1], int.from_bytes(cabecera[1:], "big")
                datos = self._leer_exacto(proceso.stdout, longitud)
                if tipo == b"F":
                    with self.cond:
                        self.frame = datos
                        self.secuencia += 1
                        self.cond.notify_all()
                elif tipo == b"S":
                    self.estado = json.loads(datos)
                    self.eventos.publicar("estado", self.estado)
        except (EOFError, OSError, ValueError):
            pass
        codigo = proceso.wait()
        for tuberia in (proceso.stdin, proceso.stdout):
            try:
                tuberia.close()
            except OSError:
                pass
        if self.parar:
            return
        log(f"El motor ha terminado (código {codigo}). Se vuelve a arrancar en 1 s.")
        self.eventos.publicar("aviso", {"texto": f"El motor se cerró (código {codigo}) y se ha reiniciado."})
        time.sleep(1)
        if not self.parar:
            self.arrancar()

    # -- comandos

    def _escribir(self, linea):
        with self.cerrojo_stdin:     # dos peticiones HTTP no pueden mezclar sus líneas
            try:
                self.proceso.stdin.write((linea + "\n").encode())
                self.proceso.stdin.flush()
            except (BrokenPipeError, OSError, AttributeError, ValueError):
                pass

    def comando(self, nombre, valor=None):
        """Valida y envía un comando. Devuelve un mensaje de error o None."""
        if nombre not in COMANDOS:
            return f"comando desconocido: {nombre}"
        regla = COMANDOS[nombre]
        if regla is None:
            self._escribir(nombre)
            return None
        try:
            if isinstance(regla, tuple):
                if valor not in regla:
                    raise ValueError
            else:
                valor = regla(valor)
        except (TypeError, ValueError):
            return f"valor no válido para {nombre}: {valor!r}"
        self.ajustes[nombre] = valor
        if nombre in ("escena", "particulas"):
            self.ajustes.pop("zoom", None)
        self._escribir(f"{nombre} {valor}")
        return None

    # -- señales

    def congelar(self, si):
        if not self.proceso or self.proceso.poll() is not None:
            return
        os.kill(self.proceso.pid, signal.SIGSTOP if si else signal.SIGCONT)
        self.congelado = si
        log(("SIGSTOP" if si else "SIGCONT") + f" → PID {self.proceso.pid}")


# ---------------------------------------------------------------- monitor /proc

def leer_ticks(ruta):
    """utime + stime de un fichero /proc/.../stat (campos 14 y 15)."""
    with open(ruta) as f:
        texto = f.read()
    campos = texto[texto.rfind(")") + 2:].split()
    return int(campos[11]) + int(campos[12]), campos[0]


def monitor(motor, eventos):
    """Lee lo que el SISTEMA OPERATIVO sabe del proceso hijo, sin preguntarle
    nada al motor: así se comparan los hilos de OpenMP con los del kernel."""
    anterior, t_anterior = {}, time.monotonic()
    while True:
        time.sleep(1)
        pid = motor.pid
        if not pid:
            continue
        ahora = time.monotonic()
        intervalo = ahora - t_anterior
        t_anterior = ahora
        try:
            hilos, actual = [], {}
            for tid in sorted(os.listdir(f"/proc/{pid}/task"), key=int):
                try:
                    ticks, estado = leer_ticks(f"/proc/{pid}/task/{tid}/stat")
                    with open(f"/proc/{pid}/task/{tid}/comm") as f:
                        nombre = f.read().strip()
                except (FileNotFoundError, ProcessLookupError):
                    continue
                actual[tid] = ticks
                usado = ticks - anterior.get(tid, ticks)
                hilos.append({"tid": int(tid), "nombre": nombre, "estado": estado,
                              "cpu": round(100 * usado / HZ / intervalo, 1)})
            anterior = actual

            def orden(h):     # principal, omp-1..N, lector, resto
                n = h["nombre"]
                if h["tid"] == pid:
                    return (0, 0)
                if n.startswith("omp-") and n[4:].isdigit():
                    return (1, int(n[4:]))
                return (2 if n == "lector-stdin" else 3, h["tid"])
            hilos.sort(key=orden)
            rss = 0
            with open(f"/proc/{pid}/status") as f:
                for linea in f:
                    if linea.startswith("VmRSS:"):
                        rss = int(linea.split()[1]) // 1024
            eventos.publicar("proceso", {
                "pid": pid, "ppid": os.getpid(), "rss": rss,
                "cpu": round(sum(h["cpu"] for h in hilos), 1),
                "hilos": hilos, "congelado": motor.congelado,
                "nucleos": os.cpu_count(),
            })
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            anterior = {}


# ---------------------------------------------------------------- benchmark

class Benchmark:
    def __init__(self, motor, eventos):
        self.motor = motor
        self.eventos = eventos
        self.cerrojo = threading.Lock()
        self.resultados = []

    def lanzar(self, particulas, pasos, escena):
        if not self.cerrojo.acquire(blocking=False):
            return False
        threading.Thread(target=self._ejecutar, args=(particulas, pasos, escena),
                         name="benchmark", daemon=True).start()
        return True

    def _ejecutar(self, particulas, pasos, escena):
        try:
            self.resultados = []
            self.eventos.publicar("bench", {"estado": "inicio", "particulas": particulas})
            # El motor en marcha competiría por la CPU y falsearía las medidas:
            # se congela con SIGSTOP (el proceso sigue vivo pero no se planifica).
            self.motor.congelar(True)
            proceso = subprocess.Popen(
                [str(BINARIO), "--bench", str(particulas), str(pasos), escena],
                stdout=subprocess.PIPE, text=True)
            log(f"Benchmark en PID {proceso.pid}")
            for linea in proceso.stdout:
                fila = json.loads(linea)
                self.resultados.append(fila)
                self.eventos.publicar("bench", {"estado": "fila", "fila": fila})
            proceso.wait()
            self.eventos.publicar("bench", {"estado": "fin", "filas": self.resultados})
        except Exception as error:     # noqa: BLE001 - se informa al panel
            self.eventos.publicar("bench", {"estado": "error", "texto": str(error)})
        finally:
            self.motor.congelar(False)
            self.cerrojo.release()


# ---------------------------------------------------------------- HTTP

class Manejador(SimpleHTTPRequestHandler):
    motor: Motor
    eventos: Eventos
    benchmark: Benchmark

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(CARPETA_WEB), **kwargs)

    def log_message(self, formato, *args):
        pass   # sin una línea por cada petición

    def _json(self, datos, codigo=200):
        cuerpo = json.dumps(datos).encode()
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def _leer_json(self):
        longitud = int(self.headers.get("Content-Length", 0))
        if longitud > 10_000:
            raise ValueError("cuerpo demasiado grande")
        return json.loads(self.rfile.read(longitud) or b"{}")

    def do_GET(self):
        ruta = self.path.split("?")[0]
        if ruta == "/stream":
            return self._stream()
        if ruta == "/eventos":
            return self._eventos()
        if ruta == "/api/estado":
            return self._json({"motor": self.motor.estado, "pid": self.motor.pid,
                               "bench": self.benchmark.resultados})
        return super().do_GET()

    def do_POST(self):
        try:
            datos = self._leer_json()
        except ValueError as error:
            return self._json({"error": str(error)}, 400)
        if self.path == "/api/comando":
            error = self.motor.comando(datos.get("nombre"), datos.get("valor"))
            return self._json({"error": error} if error else {"ok": True}, 400 if error else 200)
        if self.path == "/api/benchmark":
            try:
                particulas = max(1000, min(6_000_000, int(datos.get("particulas", 1_200_000))))
                pasos = max(1, min(200, int(datos.get("pasos", 20))))
            except (TypeError, ValueError):
                return self._json({"error": "parámetros no válidos"}, 400)
            escena = datos.get("escena") if datos.get("escena") in ("saturno", "galaxia") else "saturno"
            if not self.benchmark.lanzar(particulas, pasos, escena):
                return self._json({"error": "ya hay un benchmark en marcha"}, 409)
            return self._json({"ok": True}, 202)
        self._json({"error": "no encontrado"}, 404)

    def _stream(self):
        """MJPEG: una respuesta HTTP que no termina nunca; cada parte es un JPEG.
        Un <img src="/stream"> lo muestra como vídeo sin JavaScript."""
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        visto = 0      # secuencia 0 = todavía no hay ningún frame
        try:
            while True:
                with self.motor.cond:
                    self.motor.cond.wait_for(lambda: self.motor.secuencia != visto, timeout=5)
                    if self.motor.secuencia == visto:
                        continue
                    visto, frame = self.motor.secuencia, self.motor.frame
                self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _eventos(self):
        """Server-Sent Events: el servidor empuja JSON al navegador."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        cola = self.eventos.suscribir()
        try:
            if self.motor.estado:
                self.wfile.write(f"event: estado\ndata: {json.dumps(self.motor.estado)}\n\n".encode())
            while True:
                try:
                    self.wfile.write(cola.get(timeout=15))
                except queue.Empty:
                    self.wfile.write(b": latido\n\n")   # mantiene viva la conexión
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.eventos.baja(cola)


def main():
    parser = argparse.ArgumentParser(description="Órbita · simulación OpenMP en el navegador")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--puerto", type=int, default=8000)
    parser.add_argument("--recompilar", action="store_true")
    args = parser.parse_args()

    threading.current_thread().name = "principal"
    compilar(args.recompilar)

    eventos = Eventos()
    motor = Motor(eventos)
    motor.arrancar()
    Manejador.motor = motor
    Manejador.eventos = eventos
    Manejador.benchmark = Benchmark(motor, eventos)
    threading.Thread(target=monitor, args=(motor, eventos), name="monitor", daemon=True).start()

    servidor = ThreadingHTTPServer((args.host, args.puerto), Manejador)
    servidor.daemon_threads = True
    log(f"Abre http://{'localhost' if args.host in ('127.0.0.1', '0.0.0.0') else args.host}:{args.puerto}")
    try:
        servidor.serve_forever()
    except KeyboardInterrupt:
        log("Cerrando...")
    finally:
        motor.detener()
        servidor.server_close()


if __name__ == "__main__":
    main()
