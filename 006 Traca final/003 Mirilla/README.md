# Mirilla · central de cámaras en directo

Mirilla junta varias cámaras de la red local en un mismo panel, como una central de videovigilancia.
Las cámaras pueden ser programas Python (por TCP) o navegadores (por WebSocket).
Se pueden ver en el panel web, en un receptor de terminal o como MJPEG desde cualquier programa (VLC, otra pestaña…).

Parte de los ejercicios de webcam del tema 3 (`005-Creación de sockets`: `emisor.py`, `receptor.py`, `servidro.py` y `007 videocanvas.html`).
En ellos, una sola webcam enviaba a uno o varios receptores con la IP escrita en el código.

## Requisitos

```bash
pip install websockets opencv-python numpy
```

Python 3.10 o superior. OpenCV sólo hace falta para `emisor.py`, `receptor.py` y las pruebas: el servidor no lo usa.

## Puesta en marcha

```bash
python3 servidor.py
```

Abre <http://localhost:8001>. El servidor muestra al arrancar la IP con la que se le encuentra desde otros equipos.

Para conectar cámaras:

```bash
python3 emisor.py                                  # webcam de este equipo
python3 emisor.py 192.168.1.20 --nombre Salón      # contra la central de otro equipo
python3 emisor.py --prueba --nombre "Cámara falsa" # imagen generada, sin webcam
```

Opciones del emisor: `--fps`, `--calidad` (JPEG 10-100), `--ancho`, `--camara N` y `--ventana` (ver lo que se envía).

También se puede emitir desde el propio panel con **Emitir mi cámara**.
Los navegadores sólo dejan usar la cámara en `https` o en `localhost`, así que esa opción funciona en el equipo del servidor; desde otros equipos se usa `emisor.py`.


## Puertos

| Puerto | Protocolo | Quién lo usa |
|---|---|---|
| 5001 | TCP con protocolo binario propio | `emisor.py` y `receptor.py` |
| 8766 | WebSocket | el panel web (para ver y para emitir) |
| 8001 | HTTP | el panel, `/camara/N.mjpg` (vídeo), `/camara/N.jpg` (foto) y `/api/estado` |

Los tres se pueden cambiar con `--tcp`, `--ws` y `--http`. Son distintos de los de Garabato (5000/8765/8000) para que los dos proyectos puedan funcionar a la vez.

## Arquitectura

```
 emisor.py ──TCP──┐                                
 emisor.py ──TCP──┤        ┌──────────────┐        ├──WS───▶ panel web
 navegador ──WS───┼──────▶ │   CENTRAL    │ ──────▶┼──WS───▶ panel web
                  │        │ último frame │        └──HTTP──▶ VLC / <img> (MJPEG)
                  │        │ de cada cámara│
                  │        └──────────────┘
```

Los clientes nunca se hablan entre sí: todo pasa por la central.

### La idea clave: sólo el último frame

La central no guarda colas de frames, sino **el último frame de cada cámara** y un número de secuencia.
Cada visor recuerda qué secuencia vio por última vez y, cuando puede enviar, se lleva el frame más reciente de cada cámara.

- Si un visor va lento (wifi mala, móvil), se salta frames, pero **nunca acumula retraso**.
- Un visor lento **no frena a nadie**: su hilo se bloquea en `sendall()` sin tener el cerrojo cogido.
- El emisor tampoco se entera: la central le lee a su ritmo.

En el ejercicio original esto se hacía con una `Queue(maxsize=2)` por receptor, sacando el viejo cuando estaba llena.
El «último frame + secuencia» es la misma idea, generalizada a muchas cámaras y sin copiar los frames a cada cola.

### Protocolo TCP

TCP es un flujo de bytes: no sabe dónde acaba una imagen y empieza la siguiente.
Por eso cada mensaje lleva delante su tipo y su longitud (`protocolo.py`):

```
┌──────────┬──────────────────┬──────────────┐
│ tipo (1) │ longitud (4, BE) │ datos        │
└──────────┴──────────────────┴──────────────┘
```

| Tipo | Sentido | Datos |
|---|---|---|
| `H` hola | cliente → central | JSON `{"rol": "emisor"/"receptor", "nombre": …}` |
| `B` bienvenida | central → cliente | JSON `{"id": …}` |
| `F` frame | emisor → central | marca de tiempo (8 bytes) + JPEG |
| `F` frame | central → receptor | id de cámara (2 bytes) + marca (8) + JPEG |
| `L` lista | central → receptor | JSON con las cámaras conectadas |
| `E` error | central → cliente | JSON `{"error": …}` |

`recibir_exacto()` repite `recv()` hasta tener todos los bytes, porque `recv()` puede devolver menos de los pedidos.
Los WebSockets ya delimitan los mensajes, así que por ahí los frames viajan como mensajes binarios con la misma cabecera (sin tipo ni longitud).

La **marca de tiempo** la pone el emisor al capturar. El panel calcula `ahora − marca` y muestra la latencia de extremo a extremo (captura → pantalla).
Sólo es exacta si los relojes de los equipos están sincronizados; en el mismo equipo lo están siempre.

### Hilos y concurrencia

En un único proceso conviven:

- **`tcp-acepta`**: hace `accept()` y crea un hilo por cliente TCP.
- **`tcp-emisor-N`**: un hilo por cámara TCP, bloqueado en `recv()`, que publica cada frame en la central.
- **`tcp-receptor-N` + `tcp-vigila-N`**: dos hilos por receptor TCP. Uno espera en la `Condition` y escribe; el otro sólo lee para enterarse de que el cliente se ha ido.
- **`asyncio`**: un solo hilo con un bucle de asyncio atiende **todos** los WebSockets con corrutinas.
- **`http`**: `ThreadingHTTPServer`, con un hilo por petición (y cada MJPEG abierto es una petición que no termina).

Todos comparten la `Central`, protegida por una `threading.Condition` (un cerrojo más la posibilidad de esperar y avisar).
Quien publica un frame hace `notify_all()` y se despiertan los receptores TCP y los MJPEG.

El hilo de asyncio no puede bloquearse en una `Condition`, porque pararía todos los WebSockets.
Por eso cada visor web registra un *oyente* que, desde cualquier hilo, hace `loop.call_soon_threadsafe(evento.set)` para despertar a su corrutina.

### Protecciones

- Hay que presentarse con `H` en 10 segundos o se cierra la conexión.
- Mensajes de 4 MB como máximo. Los tipos desconocidos se rechazan.
- Cada frame debe empezar por la firma de JPEG (`FF D8 FF`); si no, se manda un error y se desconecta.
- Los nombres se limpian (sin `<`, `>` ni caracteres de control) y se recortan a 30 caracteres.
- Como máximo 16 cámaras y 64 visores.
- El panel escapa todo el texto que viene del servidor antes de pintarlo.

### En el navegador

- **Ver**: los frames llegan por WebSocket como `ArrayBuffer`. Se decodifican con `createImageBitmap` y se pintan en un `<canvas>`.
  Si llega otro frame mientras se decodifica el anterior, se queda sólo el último, igual que en el servidor.
- **Emitir**: `getUserMedia` → `<video>` → `canvas.toBlob("image/jpeg")` → se añade la marca de tiempo con un `DataView` (big-endian, como `struct` en Python) → `ws.send()`.
  Si `ws.bufferedAmount` pasa de 256 KB, el frame se salta en vez de amontonarse (control de flujo).
- Si se cae la conexión, el panel se reconecta solo, esperando 1, 2, 4… hasta 10 segundos.

## Mejoras sobre el ejercicio de clase

| Ejercicio original | Mirilla |
|---|---|
| Una sola webcam (`emisor_activo` global) | Hasta 16 cámaras a la vez, cada una con id y nombre |
| IP escrita en el código | IP y puerto por argumentos, y la central muestra su IP al arrancar |
| Sólo clientes Python con Tkinter | Python por TCP, navegador por WebSocket y cualquier programa por MJPEG |
| Sin forma de medir la latencia | Marca de tiempo en cada frame, más fps y kbps por cámara |
| Si se cae la conexión, el programa termina | Emisor, receptor y panel se reconectan solos |
| No se validaba nada | Validación del hola, del tamaño, del tipo y de la firma JPEG |
| Sin pruebas | 13 pruebas automáticas |

## Archivos

| Archivo | Qué hace |
|---|---|
| `servidor.py` | La central: TCP, WebSocket y HTTP en un solo proceso. |
| `protocolo.py` | Protocolo binario compartido. |
| `emisor.py` | Envía la webcam (o una imagen de prueba) por TCP. |
| `web/` | Panel: `index.html`, `estilo.css` y `app.js` (sin librerías). |
