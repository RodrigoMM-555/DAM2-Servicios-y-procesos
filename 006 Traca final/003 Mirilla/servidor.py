"""
servidor.py · Mirilla
---------------------
Central de cámaras en directo. Recibe vídeo de varios emisores y lo reparte a
todos los que miran, por tres vías a la vez:

    emisor.py ──TCP 5001──┐                  ┌──TCP 5001──▶ receptor.py
    navegador ──WS 8766───┤──▶  CENTRAL  ──▶─┼──WS 8766───▶ panel web
                          │  (último frame   └──HTTP 8001─▶ MJPEG (/camara/N.mjpg)
                          │   de cada cámara)

Idea clave: la central guarda SÓLO EL ÚLTIMO FRAME de cada cámara. Cada
cliente que mira se lleva el más reciente cuando puede: si uno va lento se
salta frames, pero nunca acumula retraso ni frena a los demás.

Uso:
    python3 servidor.py
    python3 servidor.py --tcp 5001 --ws 8766 --http 8001 --host 0.0.0.0
"""

import argparse
import asyncio
import json
import re
import socket
import struct
import threading
import time
from collections import deque
from datetime import datetime
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

import protocolo as p

CARPETA_WEB = Path(__file__).resolve().parent / "web"
TIEMPO_HOLA = 10          # segundos para presentarse tras conectar
MAX_CAMARAS = 16
MAX_VISORES = 64
MAX_NOMBRE = 30
SIN_SENAL = 3.0           # segundos sin frames para dar la cámara por "sin señal"
VENTANA = 2.0             # segundos para calcular fps y kbps


def log(texto):
    hilo = threading.current_thread().name
    print(f"{datetime.now():%H:%M:%S} [{hilo:<16}] {texto}", flush=True)


def limpiar_nombre(nombre, por_defecto):
    nombre = re.sub(r"[\x00-\x1f<>]", "", str(nombre or "")).strip()[:MAX_NOMBRE]
    return nombre or por_defecto


def tamano_jpeg(datos):
    """Lee ancho y alto de la cabecera SOF de un JPEG sin descomprimirlo."""
    i = 2
    try:
        while i + 9 < len(datos):
            if datos[i] != 0xFF:
                return None
            marca = datos[i + 1]
            if marca == 0xFF:
                i += 1
                continue
            if marca in (0xC0, 0xC1, 0xC2):
                alto, ancho = struct.unpack(">HH", datos[i + 5:i + 9])
                return ancho, alto
            if 0xD0 <= marca <= 0xD8:
                i += 2
                continue
            i += 2 + struct.unpack(">H", datos[i + 2:i + 4])[0]
    except struct.error:
        pass
    return None


def ip_local():
    """IP de este equipo en la red local. Un socket UDP "conectado" no envía
    nada, pero hace que el sistema elija la interfaz de salida."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


# ---------------------------------------------------------------- la central

class Camara:
    def __init__(self, id_camara, nombre, origen, direccion):
        self.id = id_camara
        self.nombre = nombre
        self.origen = origen            # "tcp" o "web"
        self.direccion = direccion
        self.desde = time.time()
        self.frame = None               # último JPEG
        self.marca = 0.0                # marca de tiempo del emisor (ms)
        self.secuencia = 0
        self.tamano = None              # (ancho, alto)
        self.llegadas = deque()         # (instante, bytes, retardo) de los últimos segundos
        self.ultimo = 0.0

    def resumen(self, ahora):
        while self.llegadas and ahora - self.llegadas[0][0] > VENTANA:
            self.llegadas.popleft()
        n = len(self.llegadas)
        return {
            "id": self.id, "nombre": self.nombre, "origen": self.origen,
            "direccion": self.direccion, "desde": self.desde * 1000,
            "frames": self.secuencia,
            "fps": round(n / VENTANA, 1),
            "kbps": round(sum(b for _, b, _ in self.llegadas) * 8 / 1000 / VENTANA),
            "retardo": round(sum(r for _, _, r in self.llegadas) / n) if n else None,
            "ancho": self.tamano[0] if self.tamano else None,
            "alto": self.tamano[1] if self.tamano else None,
            "senal": ahora - self.ultimo < SIN_SENAL,
        }


class Visor:
    def __init__(self, id_visor, tipo, direccion):
        self.id = id_visor
        self.tipo = tipo                # "navegador", "receptor tcp" o "mjpeg"
        self.direccion = direccion
        self.desde = time.time()


class Central:
    """Estado compartido por TODOS los hilos (TCP, asyncio y HTTP).

    Un único cerrojo, dentro de una Condition: quien publica un frame hace
    notify_all() y los hilos que esperan (receptores TCP, MJPEG) se despiertan.
    El hilo de asyncio no puede bloquearse en una Condition, así que se le
    avisa con call_soon_threadsafe (ver `oyentes`)."""

    def __init__(self):
        self.cond = threading.Condition()
        self.camaras = {}
        self.visores = {}
        self.siguiente = {"camara": 1, "visor": 1}
        self.version = 0                # cambia cuando entra o sale una cámara
        self.oyentes = set()            # funciones a las que avisar de cada cambio
        self.registro = deque(maxlen=40)

    def _nuevo_id(self, tipo):
        n = self.siguiente[tipo]
        self.siguiente[tipo] = n % 65535 + 1      # cabe en 2 bytes
        return n

    def _avisar(self):
        for avisar in list(self.oyentes):
            avisar()

    def anotar(self, texto):
        log(texto)
        with self.cond:
            self.registro.append({"hora": time.time() * 1000, "texto": texto})

    # -- cámaras

    def alta_camara(self, nombre, origen, direccion):
        with self.cond:
            if len(self.camaras) >= MAX_CAMARAS:
                raise p.ErrorProtocolo(f"la central está llena ({MAX_CAMARAS} cámaras)")
            camara = Camara(self._nuevo_id("camara"), nombre, origen, direccion)
            self.camaras[camara.id] = camara
            self.version += 1
            self.cond.notify_all()
        self.anotar(f"Cámara #{camara.id} «{nombre}» conectada por {origen.upper()} desde {direccion}")
        self._avisar()
        return camara

    def baja_camara(self, camara):
        with self.cond:
            if self.camaras.pop(camara.id, None) is None:
                return
            self.version += 1
            self.cond.notify_all()
        self.anotar(f"Cámara #{camara.id} «{camara.nombre}» desconectada")
        self._avisar()

    def publicar(self, camara, marca, jpeg):
        ahora = time.time()
        with self.cond:
            camara.frame = jpeg
            camara.marca = marca
            camara.secuencia += 1
            camara.ultimo = ahora
            camara.llegadas.append((ahora, len(jpeg), max(0.0, ahora * 1000 - marca)))
            if camara.tamano is None or camara.secuencia % 30 == 0:
                camara.tamano = tamano_jpeg(jpeg) or camara.tamano
            self.cond.notify_all()
        self._avisar()

    def nuevos(self, vistos):
        """Frames que un cliente aún no ha visto (sólo el último de cada cámara).
        Hay que llamarla con el cerrojo cogido. Actualiza `vistos`."""
        pendientes = []
        for c in self.camaras.values():
            if c.frame is not None and vistos.get(c.id) != c.secuencia:
                vistos[c.id] = c.secuencia
                pendientes.append((c.id, c.marca, c.frame))
        return pendientes

    def hay_nuevos(self, vistos):
        return any(c.frame is not None and vistos.get(c.id) != c.secuencia
                   for c in self.camaras.values())

    def lista(self):
        return [{"id": c.id, "nombre": c.nombre, "origen": c.origen} for c in self.camaras.values()]

    # -- visores

    def alta_visor(self, tipo, direccion):
        with self.cond:
            if len(self.visores) >= MAX_VISORES:
                raise p.ErrorProtocolo("demasiados visores conectados")
            visor = Visor(self._nuevo_id("visor"), tipo, direccion)
            self.visores[visor.id] = visor
        self.anotar(f"Visor ({tipo}) conectado desde {direccion}")
        self._avisar()
        return visor

    def baja_visor(self, visor):
        with self.cond:
            if self.visores.pop(visor.id, None) is None:
                return
        self.anotar(f"Visor ({visor.tipo}) desconectado")
        self._avisar()

    # -- resumen para el panel

    def estado(self):
        ahora = time.time()
        with self.cond:
            return {
                "tipo": "estado",
                "camaras": [c.resumen(ahora) for c in self.camaras.values()],
                "visores": [{"id": v.id, "tipo": v.tipo, "direccion": v.direccion,
                             "desde": v.desde * 1000} for v in self.visores.values()],
                "registro": list(self.registro),
                "hora": ahora * 1000,
                "hilos": threading.active_count(),
            }


# ---------------------------------------------------------------- TCP (Python)

def direccion_de(par):
    return f"{par[0]}:{par[1]}"


def servidor_tcp(central, host, puerto, listo):
    escucha = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    escucha.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    escucha.bind((host, puerto))
    escucha.listen()
    listo["tcp"] = escucha.getsockname()[1]
    log(f"TCP escuchando en {host}:{listo['tcp']}")
    while True:
        conexion, direccion = escucha.accept()
        conexion.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        threading.Thread(target=atender_tcp, args=(central, conexion, direccion),
                         name=f"tcp-{direccion[1]}", daemon=True).start()


def atender_tcp(central, conexion, direccion):
    """Un hilo por cliente TCP: primero se presenta y luego, según su rol,
    manda vídeo (emisor) o lo recibe (receptor)."""
    try:
        conexion.settimeout(TIEMPO_HOLA)
        tipo, datos = p.recibir(conexion)
        if tipo != p.HOLA:
            raise p.ErrorProtocolo("lo primero tiene que ser un mensaje de hola")
        hola = json.loads(datos)
        conexion.settimeout(None)
        if hola.get("rol") == "emisor":
            emisor_tcp(central, conexion, direccion, hola)
        elif hola.get("rol") == "receptor":
            receptor_tcp(central, conexion, direccion)
        else:
            raise p.ErrorProtocolo("rol desconocido (emisor o receptor)")
    except (p.ErrorProtocolo, ValueError, UnicodeDecodeError) as error:
        log(f"{direccion_de(direccion)}: {error}")
        try:
            p.enviar_json(conexion, p.ERROR, {"error": str(error)})
        except OSError:
            pass
    except (OSError, ConnectionError):
        pass
    finally:
        conexion.close()


def emisor_tcp(central, conexion, direccion, hola):
    nombre = limpiar_nombre(hola.get("nombre"), f"Cámara {direccion[0]}")
    camara = central.alta_camara(nombre, "tcp", direccion_de(direccion))
    threading.current_thread().name = f"tcp-emisor-{camara.id}"
    try:
        p.enviar_json(conexion, p.BIENVENIDA, {"id": camara.id})
        while True:
            tipo, datos = p.recibir(conexion)
            if tipo != p.FRAME:
                continue
            marca, jpeg = p.leer_frame_emisor(datos)
            if not p.es_jpeg(jpeg):
                raise p.ErrorProtocolo("el frame no es un JPEG")
            central.publicar(camara, marca, jpeg)
    finally:
        central.baja_camara(camara)


def receptor_tcp(central, conexion, direccion):
    """Dos hilos por receptor: éste ESCRIBE y otro LEE sólo para enterarse de
    que el cliente se ha ido (recv devuelve b"")."""
    visor = central.alta_visor("receptor tcp", direccion_de(direccion))
    threading.current_thread().name = f"tcp-receptor-{visor.id}"
    cerrado = threading.Event()

    def vigilar():
        try:
            while conexion.recv(1024):
                pass
        except OSError:
            pass
        cerrado.set()
        with central.cond:
            central.cond.notify_all()      # despierta al escritor para que acabe

    threading.Thread(target=vigilar, name=f"tcp-vigila-{visor.id}", daemon=True).start()
    try:
        p.enviar_json(conexion, p.BIENVENIDA, {"id": visor.id})
        vistos, version = {}, -1
        while not cerrado.is_set():
            with central.cond:
                central.cond.wait_for(lambda: cerrado.is_set() or central.version != version
                                      or central.hay_nuevos(vistos), timeout=1)
                lista = None
                if central.version != version:
                    version, lista = central.version, central.lista()
                pendientes = central.nuevos(vistos)
            # Se envía FUERA del cerrojo: si este cliente es lento, sendall()
            # se bloquea aquí, pero los demás hilos siguen trabajando.
            if lista is not None:
                p.enviar_json(conexion, p.LISTA, lista)
            for id_camara, marca, jpeg in pendientes:
                p.enviar(conexion, p.FRAME, p.frame_receptor(id_camara, marca, jpeg))
    finally:
        central.baja_visor(visor)


# ---------------------------------------------------------------- WebSocket (navegador)

def lanzar_websocket(central, host, puerto, listo):
    """Los navegadores no pueden abrir sockets TCP, pero sí WebSockets.
    Se atienden con corrutinas en un único hilo con su bucle de asyncio."""

    async def manejar(ws):
        direccion = direccion_de(ws.remote_address[:2])
        try:
            hola = json.loads(await asyncio.wait_for(ws.recv(), TIEMPO_HOLA))
            if hola.get("rol") == "visor":
                await visor_ws(central, ws, direccion)
            elif hola.get("rol") == "emisor":
                await emisor_ws(central, ws, direccion, hola)
            else:
                raise p.ErrorProtocolo("rol desconocido (visor o emisor)")
        except (p.ErrorProtocolo, ValueError, TypeError, AttributeError) as error:
            try:
                await ws.send(json.dumps({"tipo": "error", "error": str(error)}))
            except ConnectionClosed:
                pass
        except (ConnectionClosed, TimeoutError):
            pass

    async def principal():
        async with serve(manejar, host, puerto, max_size=p.MAX_MENSAJE,
                         compression=None) as servidor:     # JPEG ya va comprimido
            listo["ws"] = servidor.sockets[0].getsockname()[1]
            log(f"WebSocket escuchando en {host}:{listo['ws']}")
            await asyncio.get_running_loop().create_future()   # para siempre

    threading.Thread(target=lambda: asyncio.run(principal()), name="asyncio", daemon=True).start()


async def visor_ws(central, ws, direccion):
    bucle = asyncio.get_running_loop()
    hay_algo = asyncio.Event()

    def avisar():                   # se llama desde CUALQUIER hilo
        bucle.call_soon_threadsafe(hay_algo.set)

    visor = central.alta_visor("navegador", direccion)
    central.oyentes.add(avisar)

    async def escuchar():
        async for mensaje in ws:    # sólo para detectar que se cierra
            pass

    escucha = asyncio.create_task(escuchar())
    try:
        await ws.send(json.dumps({"tipo": "bienvenida", "id": visor.id}))
        vistos, version, ultimo_estado = {}, -1, 0.0
        while not escucha.done():
            try:
                await asyncio.wait_for(hay_algo.wait(), timeout=1)
            except TimeoutError:
                pass
            hay_algo.clear()
            with central.cond:      # cerrojo muy breve: sólo copia referencias
                pendientes = central.nuevos(vistos)
                cambio = central.version != version
                version = central.version
            ahora = time.monotonic()
            if cambio or ahora - ultimo_estado >= 1:
                ultimo_estado = ahora
                await ws.send(json.dumps(central.estado()))
            for id_camara, marca, jpeg in pendientes:
                # Si el navegador va lento, este await espera a que se vacíe
                # el búfer; mientras, los frames intermedios se pierden.
                await ws.send(p.frame_receptor(id_camara, marca, jpeg))
    except ConnectionClosed:
        pass
    finally:
        escucha.cancel()
        central.oyentes.discard(avisar)
        central.baja_visor(visor)


async def emisor_ws(central, ws, direccion, hola):
    nombre = limpiar_nombre(hola.get("nombre"), "Navegador")
    camara = central.alta_camara(nombre, "web", direccion)
    try:
        await ws.send(json.dumps({"tipo": "bienvenida", "id": camara.id}))
        async for mensaje in ws:
            if not isinstance(mensaje, bytes):
                continue
            try:
                marca, jpeg = p.leer_frame_emisor(mensaje)
            except p.ErrorProtocolo:
                continue
            if p.es_jpeg(jpeg):
                central.publicar(camara, marca, jpeg)
    finally:
        central.baja_camara(camara)


# ---------------------------------------------------------------- HTTP

class Manejador(SimpleHTTPRequestHandler):
    central: Central
    info: dict

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(CARPETA_WEB), **kwargs)

    def log_message(self, formato, *args):
        pass

    def _responder(self, cuerpo, tipo, codigo=200):
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(cuerpo)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(cuerpo)

    def do_GET(self):
        ruta = self.path.split("?")[0]
        if ruta == "/api/info":
            return self._responder(json.dumps(self.info).encode(), "application/json")
        if ruta == "/api/estado":
            return self._responder(json.dumps(self.central.estado()).encode(), "application/json")
        m = re.fullmatch(r"/camara/(\d+)\.(jpg|mjpg)", ruta)
        if m:
            with self.central.cond:
                camara = self.central.camaras.get(int(m.group(1)))
            if camara is None or camara.frame is None:
                return self._responder(b"camara no encontrada", "text/plain", 404)
            if m.group(2) == "jpg":
                return self._responder(camara.frame, "image/jpeg")
            return self._mjpeg(camara)
        return super().do_GET()

    def _mjpeg(self, camara):
        """MJPEG: una respuesta HTTP infinita en la que cada parte es un JPEG.
        Lo abren un <img>, VLC o el propio navegador, sin JavaScript."""
        try:
            visor = self.central.alta_visor("mjpeg", direccion_de(self.client_address))
        except p.ErrorProtocolo as error:
            return self._responder(str(error).encode(), "text/plain; charset=utf-8", 503)
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=mirilla")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        visto = 0
        try:
            while True:
                with self.central.cond:
                    self.central.cond.wait_for(
                        lambda: camara.secuencia != visto or camara.id not in self.central.camaras,
                        timeout=5)
                    if camara.id not in self.central.camaras:
                        return
                    if camara.secuencia == visto:
                        continue
                    visto, jpeg = camara.secuencia, camara.frame
                self.wfile.write(b"--mirilla\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self.central.baja_visor(visor)


def lanzar_http(central, host, puerto, listo):
    Manejador.central = central
    Manejador.info = listo
    servidor = ThreadingHTTPServer((host, puerto), Manejador)
    servidor.daemon_threads = True
    listo["http"] = servidor.server_address[1]
    threading.Thread(target=servidor.serve_forever, name="http", daemon=True).start()
    return servidor


# ---------------------------------------------------------------- arranque

def arrancar(host="0.0.0.0", tcp=5001, ws=8766, http=8001):
    """Arranca los tres servidores y devuelve (central, info). Lo usan main() y las pruebas."""
    central = Central()
    info = {"ip": ip_local(), "nombre": socket.gethostname()}
    threading.Thread(target=servidor_tcp, args=(central, host, tcp, info),
                     name="tcp-acepta", daemon=True).start()
    lanzar_websocket(central, host, ws, info)
    lanzar_http(central, host, http, info)
    fin = time.time() + 5
    while not {"tcp", "ws", "http"} <= info.keys():
        if time.time() > fin:
            raise RuntimeError("no se pudieron abrir los puertos")
        time.sleep(0.02)
    return central, info


def main():
    parser = argparse.ArgumentParser(description="Mirilla · central de cámaras en directo")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--tcp", type=int, default=5001)
    parser.add_argument("--ws", type=int, default=8766)
    parser.add_argument("--http", type=int, default=8001)
    args = parser.parse_args()
    threading.current_thread().name = "principal"

    central, info = arrancar(args.host, args.tcp, args.ws, args.http)
    log(f"Panel:   http://localhost:{info['http']}   ·   en la red: http://{info['ip']}:{info['http']}")
    log(f"Emisor:  python3 emisor.py {info['ip']} --nombre Salón")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        log("Cerrando...")


if __name__ == "__main__":
    main()
