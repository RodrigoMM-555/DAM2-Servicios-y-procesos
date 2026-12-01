"""
emisor.py · Mirilla
-------------------
Captura la webcam con OpenCV y la envía a la central por TCP.

Uso:
    python3 emisor.py                              (localhost, webcam 0)
    python3 emisor.py 192.168.1.20 --nombre Salón --fps 20 --calidad 70
    python3 emisor.py --prueba --nombre "Cámara falsa"   (sin webcam: imagen generada)
    python3 emisor.py --ventana                    (muestra lo que envía)
 http://localhost:8001
 
Si se corta la conexión, vuelve a intentarlo esperando cada vez más
(1, 2, 4... hasta 10 segundos).
"""

import argparse
import json
import math
import socket
import time
import unicodedata

import cv2
import numpy as np

import protocolo as p


class FuentePrueba:
    """Imagen animada generada, para probar sin webcam (o con muchas cámaras)."""

    def __init__(self, ancho, alto, nombre):
        self.ancho, self.alto = ancho, alto
        # OpenCV sólo dibuja ASCII: "Jardín" → "Jardin"
        self.nombre = unicodedata.normalize("NFKD", nombre).encode("ascii", "ignore").decode()
        self.inicio = time.time()
        self.tono = hash(nombre) % 180

    def read(self):
        t = time.time() - self.inicio
        x = np.linspace(0, 1, self.ancho, dtype=np.float32)
        y = np.linspace(0, 1, self.alto, dtype=np.float32)[:, None]
        h = ((self.tono + 40 * np.sin(x * 4 + t) + 30 * np.cos(y * 3 - t * 0.7)) % 180).astype(np.uint8)
        hsv = np.dstack([np.broadcast_to(h, (self.alto, self.ancho)),
                         np.full((self.alto, self.ancho), 150, np.uint8),
                         np.full((self.alto, self.ancho), 170, np.uint8)])
        img = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)
        cx = int(self.ancho / 2 + math.cos(t * 1.3) * self.ancho * 0.3)
        cy = int(self.alto / 2 + math.sin(t * 1.7) * self.alto * 0.3)
        cv2.circle(img, (cx, cy), self.alto // 10, (255, 255, 255), -1, cv2.LINE_AA)
        # Texto en el centro (las esquinas las usa el panel para sus rótulos)
        for texto, escala, dy in ((self.nombre, 1.2, -10), (time.strftime("%H:%M:%S"), 0.8, 30)):
            (an, _), _ = cv2.getTextSize(texto, cv2.FONT_HERSHEY_SIMPLEX, escala, 2)
            cv2.putText(img, texto, ((self.ancho - an) // 2, self.alto // 2 + dy),
                        cv2.FONT_HERSHEY_SIMPLEX, escala, (255, 255, 255), 2, cv2.LINE_AA)
        return True, img

    def release(self):
        pass


def abrir_fuente(args):
    if args.prueba:
        return FuentePrueba(args.ancho, args.ancho * 3 // 4, args.nombre)
    camara = cv2.VideoCapture(args.camara)
    camara.set(cv2.CAP_PROP_FRAME_WIDTH, args.ancho)
    camara.set(cv2.CAP_PROP_FRAME_HEIGHT, args.ancho * 3 // 4)
    if not camara.isOpened():
        raise SystemExit(f"No se puede abrir la webcam {args.camara}. Prueba con --prueba.")
    return camara


def conectar(args):
    conexion = socket.create_connection((args.host, args.puerto), timeout=5)
    conexion.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    p.enviar_json(conexion, p.HOLA, {"rol": "emisor", "nombre": args.nombre})
    tipo, datos = p.recibir(conexion)
    respuesta = json.loads(datos)
    if tipo == p.ERROR:
        raise p.ErrorProtocolo(respuesta["error"])
    conexion.settimeout(None)
    return conexion, respuesta["id"]


def transmitir(args, fuente, conexion):
    intervalo = 1 / args.fps
    enviados, bytes_enviados, t_info = 0, 0, time.time()
    while True:
        inicio = time.time()
        correcto, frame = fuente.read()
        if not correcto:
            raise SystemExit("La cámara ha dejado de dar imágenes.")
        if frame.shape[1] != args.ancho:
            frame = cv2.resize(frame, (args.ancho, round(frame.shape[0] * args.ancho / frame.shape[1])))
        marca = p.ahora_ms()                     # momento de la captura
        correcto, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, args.calidad])
        if not correcto:
            continue
        datos = jpeg.tobytes()
        # Si la red va lenta, sendall() se bloquea: la cámara no se adelanta a la red.
        p.enviar(conexion, p.FRAME, p.frame_emisor(datos, marca))
        enviados += 1
        bytes_enviados += len(datos)

        if args.ventana:
            cv2.imshow(f"Mirilla · emisor «{args.nombre}»", frame)
            if cv2.waitKey(1) == 27:
                raise KeyboardInterrupt

        if time.time() - t_info >= 5:
            transcurrido = time.time() - t_info
            print(f"  {enviados / transcurrido:4.1f} fps · {bytes_enviados * 8 / 1000 / transcurrido:6.0f} kbps"
                  f" · {bytes_enviados / max(1, enviados) / 1024:5.1f} KB/frame", flush=True)
            enviados, bytes_enviados, t_info = 0, 0, time.time()

        espera = intervalo - (time.time() - inicio)
        if espera > 0:
            time.sleep(espera)


def main():
    parser = argparse.ArgumentParser(description="Emisor de vídeo para Mirilla")
    parser.add_argument("host", nargs="?", default="localhost")
    parser.add_argument("--puerto", type=int, default=5001)
    parser.add_argument("--nombre", default=socket.gethostname())
    parser.add_argument("--camara", type=int, default=0, help="índice de la webcam (0, 1...)")
    parser.add_argument("--fps", type=float, default=15)
    parser.add_argument("--calidad", type=int, default=70, help="calidad JPEG 10-100")
    parser.add_argument("--ancho", type=int, default=640)
    parser.add_argument("--prueba", action="store_true", help="imagen generada en vez de webcam")
    parser.add_argument("--ventana", action="store_true", help="mostrar lo que se envía")
    args = parser.parse_args()
    args.fps = max(1.0, min(60.0, args.fps))
    args.calidad = max(10, min(100, args.calidad))

    fuente = abrir_fuente(args)
    espera = 1
    try:
        while True:
            try:
                conexion, id_camara = conectar(args)
                print(f"Conectado a {args.host}:{args.puerto} como cámara #{id_camara} «{args.nombre}»")
                espera = 1
                try:
                    transmitir(args, fuente, conexion)
                finally:
                    conexion.close()
            except (OSError, ConnectionError, p.ErrorProtocolo) as error:
                print(f"Sin conexión ({error}). Reintento en {espera} s...")
                time.sleep(espera)
                espera = min(10, espera * 2)
    except KeyboardInterrupt:
        print("\nAdiós.")
    finally:
        fuente.release()
        if args.ventana:
            cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
