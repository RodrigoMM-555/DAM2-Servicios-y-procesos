# Órbita · simulación de partículas con OpenMP

Órbita simula más de un millón de partículas en C++ con OpenMP y las muestra en directo en el navegador.
Desde el panel se cambia el número de hilos y el tipo de reparto mientras corre la simulación.
Así se ve qué parte del programa escala con más hilos, cuál no, y por qué.

Parte del ejercicio `009-mejoradoo.cpp` del tema 1 (Saturno con OpenMP y OpenCV), que se veía en una ventana de OpenCV con los hilos fijos al arrancar.

## Requisitos

- Linux (el monitor de hilos lee `/proc`).
- `g++` con OpenMP y OpenCV 4:

  ```bash
  sudo apt install build-essential pkg-config libopencv-dev
  ```

- Python 3.10 o superior, sin librerías externas.

## Puesta en marcha

```bash
python3 servidor.py
```

La primera vez compila el motor solo (`motor/orbita`), y vuelve a compilarlo cada vez que cambia `orbita.cpp`.
Después abre <http://localhost:8000>.

Opciones: `--puerto 8080`, `--host 0.0.0.0` (para verlo desde otro equipo) y `--recompilar`.

Para lanzar las pruebas:

```bash
python3 pruebas.py
```

## Qué se ve en el panel

| Zona | Qué muestra |
|---|---|
| Visor | La simulación en vídeo MJPEG. Arrastrando se cambia la inclinación, con la rueda el zoom y con la barra espaciadora se pausa. |
| Anatomía de un frame | Cuánto tarda cada fase: física y pintar son **paralelas**, clasificar y JPEG son **secuenciales**. Con eso calcula el techo de Amdahl. |
| Trabajo por hilo | Lo que tardó cada hilo OpenMP en su parte del bucle. Con `static` sobre la galaxia se ve un desequilibrio enorme, y con `dynamic` desaparece. |
| El proceso visto por el SO | Los hilos del proceso hijo leídos de `/proc/<pid>/task`, con su nombre, su TID y su CPU. |
| Benchmark | Lanza **otro proceso** (`orbita --bench`) que mide 1, 2, 4… N hilos y dibuja el speedup frente al ideal. |

## Arquitectura

```
┌──────────── navegador ────────────┐
│ <img src=/stream>   EventSource   │  fetch POST /api/comando
└──────┬──────────────────┬─────────┘
       │ MJPEG            │ SSE (JSON)
┌──────┴──────────────────┴──────────────────────────────┐
│ servidor.py  (proceso PADRE, Python)                    │
│  hilos: HTTP (uno por petición) · lector-motor ·        │
│         monitor (/proc) · benchmark                     │
└──────┬─────────────────────────────▲───────────────────┘
       │ stdin: "hilos 8\n"           │ stdout: [F|S][longitud][datos]
┌──────▼──────────────────────────────┴───────────────────┐
│ motor/orbita --stdio  (proceso HIJO, C++)                │
│  omp-0 … omp-N-1: física y pintado en paralelo           │
│  lector-stdin: lee comandos sin bloquear el bucle        │
└──────────────────────────────────────────────────────────┘
```

### Comunicación entre procesos

El padre crea el hijo con `subprocess.Popen` y se comunican por dos **tuberías anónimas**.

- **stdin (padre → hijo)**: comandos de texto, uno por línea (`hilos 8`, `reparto static`, `escena galaxia`…).
  El servidor sólo reenvía los comandos de una lista blanca y valida su valor antes.
- **stdout (hijo → padre)**: un protocolo binario propio, con 1 byte de tipo (`F` = frame JPEG, `S` = estadísticas JSON), 4 bytes de longitud y los datos.
  Hace falta la longitud porque una tubería es un flujo de bytes y no respeta dónde acaba cada mensaje.

Si el padre muere, se cierra la tubería: el hijo lee EOF en stdin y termina solo, así que no queda huérfano.
Si el hijo muere, el padre lo detecta al leer EOF en stdout y lo vuelve a arrancar con los mismos ajustes.

### Señales

Durante el benchmark, el servidor envía `SIGSTOP` al motor, que pasa a estado `T`: sigue existiendo, pero el planificador no le da CPU.
Así no compite con el proceso del benchmark. Al acabar, `SIGCONT` lo reanuda justo donde estaba.

### Paralelismo en el motor

Cada frame tiene cuatro fases:

1. **Física (paralela).** Cada partícula sólo depende de sí misma (la atrae el centro), así que el bucle se reparte sin cerrojos.
   Se recorre en bloques de 4096 partículas para que `dynamic` no tenga que pedir trabajo partícula a partícula.
2. **Clasificar (secuencial).** Una ordenación por cuentas agrupa las partículas por capa (detrás o delante del planeta) y por franja horizontal.
   Se deja secuencial a propósito: es la parte que no escala y la que pone el techo de Amdahl.
3. **Pintar (paralela).** La imagen se divide en 200 franjas. Cada franja la pinta un solo hilo y sólo escribe dentro de ella, así que dos hilos nunca tocan el mismo píxel.
   Las franjas centrales tienen muchas más partículas que las de los bordes, y por eso el tipo de reparto se nota tanto aquí.
4. **JPEG (secuencial).** `cv::imencode`.

El reparto se elige en tiempo de ejecución con `schedule(runtime)` y `omp_set_schedule()`, así que cambiarlo no exige recompilar.
Cada hilo mide su propio tiempo gracias a `nowait`: sin él, todos esperarían en la barrera y todos marcarían lo mismo.

Los hilos de OpenMP se nombran con `pthread_setname_np` (`omp-0`, `omp-1`…) y el lector de comandos se llama `lector-stdin`.
Por eso el panel, `top -H` o `htop` los distinguen de los hilos del pool TBB que crea OpenCV, que conservan el nombre `orbita`.

### Hilos en el servidor

- `ThreadingHTTPServer` atiende cada petición en un hilo, y `/stream` y `/eventos` son conexiones que no terminan nunca.
- El hilo `lector-motor` deja cada frame en una variable protegida por una `threading.Condition` y despierta a todos los `/stream` con `notify_all()`.
  Cada visor envía siempre el último frame: si uno va lento se salta frames, pero no frena a los demás.
- Los eventos SSE usan una cola por navegador. Si una cola se llena, se descartan mensajes de ese navegador y nada más.
- Un `Lock` impide que dos peticiones escriban a la vez en el stdin del motor y mezclen sus líneas.

## Archivos

| Archivo | Qué hace |
|---|---|
| `motor/orbita.cpp` | Motor de simulación (modos `--stdio`, `--bench` y `--captura`). |
| `servidor.py` | Proceso padre: compila, lanza y vigila el motor, y sirve el panel. |
| `web/` | Panel: `index.html`, `estilo.css` y `app.js` (sin librerías). |
| `pruebas.py` | Pruebas automáticas (`unittest`). |
