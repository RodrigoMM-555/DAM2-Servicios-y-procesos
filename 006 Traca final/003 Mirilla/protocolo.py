"""
protocolo.py · Mirilla
----------------------
Protocolo binario de Mirilla sobre TCP, compartido por servidor, emisor y receptor.

TCP es un FLUJO de bytes: no sabe dónde acaba una imagen y empieza la
siguiente. Por eso cada mensaje lleva delante su tipo y su longitud:

    ┌──────────┬────────────────────┬──────────────────────┐
    │ tipo (1) │ longitud (4, BE)   │ datos (longitud)     │
    └──────────┴────────────────────┴──────────────────────┘

Tipos:
    H  hola        cliente → servidor   JSON {"rol": "emisor"|"receptor", "nombre": ...}
    B  bienvenida  servidor → cliente   JSON {"id": ..., "servidor": ...}
    F  frame       emisor → servidor    [8 bytes marca de tiempo][JPEG]
                   servidor → receptor  [2 bytes id cámara][8 bytes marca de tiempo][JPEG]
    L  lista       servidor → receptor  JSON [{"id":..., "nombre":...}, ...]
    E  error       servidor → cliente   JSON {"error": "..."}

La marca de tiempo es un double (milisegundos desde 1970) puesto por el
emisor al capturar la imagen; sirve para medir la latencia.
"""

import json
import struct
import time

HOLA, BIENVENIDA, FRAME, LISTA, ERROR = b"H", b"B", b"F", b"L", b"E"
TIPOS = {HOLA, BIENVENIDA, FRAME, LISTA, ERROR}
MAX_MENSAJE = 4 * 1024 * 1024        # 4 MB: de sobra para un JPEG Full HD

CABECERA = struct.Struct("!cI")      # tipo + longitud
MARCA = struct.Struct("!d")          # marca de tiempo (double)
ID_CAMARA = struct.Struct("!H")      # id de cámara (unsigned short)


class ErrorProtocolo(Exception):
    pass


def ahora_ms():
    return time.time() * 1000.0


def recibir_exacto(conexion, cantidad):
    """recv() puede devolver MENOS bytes de los pedidos: se repite hasta tenerlos."""
    datos = bytearray()
    while len(datos) < cantidad:
        bloque = conexion.recv(cantidad - len(datos))
        if not bloque:
            raise ConnectionError("conexión cerrada")
        datos.extend(bloque)
    return bytes(datos)


def recibir(conexion):
    """Lee un mensaje completo. Devuelve (tipo, datos)."""
    tipo, longitud = CABECERA.unpack(recibir_exacto(conexion, CABECERA.size))
    if tipo not in TIPOS:
        raise ErrorProtocolo(f"tipo de mensaje desconocido: {tipo!r}")
    if longitud > MAX_MENSAJE:
        raise ErrorProtocolo(f"mensaje demasiado grande: {longitud} bytes")
    return tipo, recibir_exacto(conexion, longitud)


def empaquetar(tipo, datos):
    return CABECERA.pack(tipo, len(datos)) + datos


def enviar(conexion, tipo, datos):
    # sendall() repite send() hasta que salen todos los bytes
    conexion.sendall(empaquetar(tipo, datos))


def enviar_json(conexion, tipo, objeto):
    enviar(conexion, tipo, json.dumps(objeto, ensure_ascii=False).encode())


def es_jpeg(datos):
    return datos[:3] == b"\xff\xd8\xff"


# -- frames

def frame_emisor(jpeg, marca=None):
    return MARCA.pack(ahora_ms() if marca is None else marca) + jpeg


def leer_frame_emisor(datos):
    if len(datos) <= MARCA.size:
        raise ErrorProtocolo("frame vacío")
    return MARCA.unpack_from(datos)[0], datos[MARCA.size:]


def frame_receptor(id_camara, marca, jpeg):
    return ID_CAMARA.pack(id_camara) + MARCA.pack(marca) + jpeg


def leer_frame_receptor(datos):
    id_camara = ID_CAMARA.unpack_from(datos)[0]
    marca = MARCA.unpack_from(datos, ID_CAMARA.size)[0]
    return id_camara, marca, datos[ID_CAMARA.size + MARCA.size:]
