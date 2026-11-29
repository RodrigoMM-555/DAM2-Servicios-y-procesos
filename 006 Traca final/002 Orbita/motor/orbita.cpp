// ============================================================================
// orbita.cpp · motor de simulación de partículas con OpenMP
// ----------------------------------------------------------------------------
// Parte del ejercicio "009-mejoradoo.cpp" (Saturno con OpenMP) del tema 1.
//
// Modos de uso:
//   ./orbita --stdio                  lo lanza servidor.py como proceso hijo:
//                                     lee comandos por stdin y escribe frames
//                                     JPEG y estadísticas por stdout.
//   ./orbita --bench [N] [PASOS]      mide física+render con 1, 2, 4... hilos
//                                     y escribe una línea JSON por medición.
//   ./orbita --captura f.png [PASOS] [ESCENA] [HILOS]
//                                     simula PASOS frames y guarda una imagen.
//
// Protocolo de stdout en modo --stdio (binario):
//   [1 byte tipo]['F' frame JPEG | 'S' estadísticas JSON]
//   [4 bytes longitud, big-endian][longitud bytes de datos]
//
// Comandos por stdin (uno por línea, texto):
//   hilos N | particulas N | escena saturno|galaxia | reparto static|dynamic|guided
//   dt X | inclinacion X | zoom X | brillo X | calidad N | fps N | pausa 0|1
//   reiniciar | salir
// ============================================================================

#include <opencv2/core.hpp>
#include <opencv2/imgcodecs.hpp>
#include <opencv2/imgproc.hpp>
#include <omp.h>

#include <algorithm>
#include <atomic>
#include <chrono>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <deque>
#include <iostream>
#include <mutex>
#include <random>
#include <sstream>
#include <string>
#include <thread>
#include <vector>
#include <pthread.h>
#include <unistd.h>

using namespace std;

constexpr int ANCHO = 1200;
constexpr int ALTO = 800;
constexpr float PI = 3.14159265358979323846f;
constexpr int FRANJAS = 200;   // franjas horizontales de 4 píxeles para pintar

// ---------------------------------------------------------------- tipos

struct Particula {
    float x, y;          // posición en el plano del disco
    float vx, vy;        // velocidad
    uint8_t r, g, b;     // color
    uint8_t tamano;      // 1 = un píxel, 2 = pequeño destello
};

// Lo que se pinta: posición ya proyectada en pantalla.
struct Punto {
    int x, y;
    uint8_t r, g, b, tamano;
    uint8_t capa;        // 0 = detrás del planeta, 1 = delante
};

struct Config {
    string escena = "saturno";
    int particulas = 1'200'000;
    int hilos = 1;
    string reparto = "dynamic";
    float dt = 0.15f;
    float inclinacion = 0.35f;
    float zoom = 1.0f;
    int calidad = 80;
    int fpsMax = 60;
    float brillo = 1.0f;     // exposición
    bool pausado = false;
};

// Tiempos de un frame. Separan lo que se hace en paralelo de lo secuencial,
// para poder ver la ley de Amdahl en el panel.
struct Medidas {
    double fisica = 0, clasificar = 0, render = 0, jpeg = 0, total = 0;
    vector<double> msHiloFisica, msHiloRender;
    vector<long> puntosHiloRender;
};

// ---------------------------------------------------------------- escenas

// Saturno: masa puntual (Kepler). Galaxia: curva de rotación plana
// (la velocidad casi no depende del radio, como en las galaxias reales).
struct Fisica {
    bool kepler = true;
    float gm = 120000.0f;   // G*M para Kepler
    float v2 = 0;           // velocidad² para la curva plana
    float suavizado = 25.0f;
    bool planeta = true;
    float radioPlaneta = 65.0f;
};

Fisica fisicaDe(const string &escena) {
    Fisica f;
    if (escena == "galaxia") {
        f.kepler = false;
        f.v2 = 26.0f * 26.0f;
        f.suavizado = 400.0f;
        f.planeta = false;
    }
    return f;
}

static uint8_t sat(float v) { return (uint8_t)max(0.0f, min(255.0f, v)); }

void generarSaturno(vector<Particula> &ps, int n, mt19937 &rng) {
    uniform_real_distribution<float> azar(0.0f, 1.0f);
    const Fisica f = fisicaDe("saturno");
    ps.clear();
    ps.reserve(n);
    while ((int)ps.size() < n) {
        float angulo = azar(rng) * 2.0f * PI;
        float radio = 110.0f + azar(rng) * 230.0f;
        // Divisiones entre anillos (como la de Cassini)
        if ((radio > 190 && radio < 210) || (radio > 275 && radio < 285)) continue;

        Particula p;
        p.x = cos(angulo) * radio;
        p.y = sin(angulo) * radio;
        float v = sqrt(f.gm / radio);
        p.vx = -sin(angulo) * v;
        p.vy = cos(angulo) * v;

        // Anillo interior más oscuro, exterior más claro
        float base = radio < 200 ? 0.55f : (radio < 280 ? 0.9f : 0.7f);
        float brillo = (150 + azar(rng) * 105) * base;
        p.r = sat(brillo);
        p.g = sat(brillo * 0.86f);
        p.b = sat(brillo * 0.66f);
        p.tamano = azar(rng) > 0.985f ? 2 : 1;
        ps.push_back(p);
    }
}

void generarGalaxia(vector<Particula> &ps, int n, mt19937 &rng) {
    uniform_real_distribution<float> azar(0.0f, 1.0f);
    normal_distribution<float> ruido(0.0f, 1.0f);
    const Fisica f = fisicaDe("galaxia");
    const int brazos = 3;
    ps.clear();
    ps.reserve(n);
    for (int i = 0; i < n; i++) {
        // Radio con distribución exponencial: muchas estrellas en el centro
        float radio = 2.0f - 85.0f * log(1.0f - azar(rng) * 0.985f);
        radio = min(radio, 380.0f);
        float angulo;
        bool enBrazo = azar(rng) < 0.75f;
        if (enBrazo) {
            int brazo = (int)(azar(rng) * brazos);
            // Espiral logarítmica + dispersión
            angulo = brazo * 2 * PI / brazos + log(radio) * 2.2f + ruido(rng) * 0.28f;
        } else {
            angulo = azar(rng) * 2 * PI;
        }
        Particula p;
        p.x = cos(angulo) * radio;
        p.y = sin(angulo) * radio;
        float r2 = radio * radio;
        float v = sqrt(f.v2 * r2 / (r2 + f.suavizado));
        p.vx = -sin(angulo) * v;
        p.vy = cos(angulo) * v;

        // Centro amarillento, brazos azulados, algunas regiones rosas
        float t = min(1.0f, radio / 220.0f);
        float brillo = 110 + azar(rng) * 120;
        float rr = brillo * (1.25f - 0.55f * t);
        float gg = brillo * (1.05f - 0.25f * t);
        float bb = brillo * (0.70f + 0.60f * t);
        if (enBrazo && azar(rng) < 0.02f) { rr = 255; gg = 90; bb = 190; }
        p.r = sat(rr);
        p.g = sat(gg);
        p.b = sat(bb);
        p.tamano = azar(rng) > 0.99f ? 2 : 1;
        ps.push_back(p);
    }
}

void generar(vector<Particula> &ps, const Config &c, unsigned semilla) {
    mt19937 rng(semilla);
    if (c.escena == "galaxia") generarGalaxia(ps, c.particulas, rng);
    else generarSaturno(ps, c.particulas, rng);
}

// ---------------------------------------------------------------- fondo y planeta

// Cielo con estrellas fijas: se calcula una vez y se copia en cada frame.
cv::Mat crearFondo() {
    cv::Mat fondo(ALTO, ANCHO, CV_8UC3, cv::Scalar(12, 6, 5));
    mt19937 rng(7);
    uniform_int_distribution<int> px(0, ANCHO - 1), py(0, ALTO - 1), br(30, 140);
    for (int i = 0; i < 900; i++) {
        int b = br(rng);
        fondo.at<cv::Vec3b>(py(rng), px(rng)) = cv::Vec3b(b, b, b);
    }
    return fondo;
}

// Planeta con sombreado esférico y bandas. Se recalcula sólo al cambiar el zoom.
// Cada píxel es independiente, así que se reparte entre hilos.
struct Planeta {
    float zoom = -1;
    cv::Mat imagen, mascara;
    int radio = 0;
};

void prepararPlaneta(Planeta &pl, float radioBase, float zoom) {
    if (pl.zoom == zoom) return;
    pl.zoom = zoom;
    pl.radio = max(2, (int)(radioBase * zoom));
    int lado = pl.radio * 2 + 1;
    pl.imagen = cv::Mat(lado, lado, CV_8UC3, cv::Scalar(0, 0, 0));
    pl.mascara = cv::Mat(lado, lado, CV_8UC1, cv::Scalar(0));
    const float lx = -0.45f, ly = -0.55f, lz = 0.70f;  // dirección de la luz

    #pragma omp parallel for schedule(static)
    for (int j = 0; j < lado; j++) {
        for (int i = 0; i < lado; i++) {
            float dx = (i - pl.radio) / (float)pl.radio;
            float dy = (j - pl.radio) / (float)pl.radio;
            float d2 = dx * dx + dy * dy;
            if (d2 > 1.0f) continue;
            float dz = sqrt(1.0f - d2);
            float luz = max(0.06f, dx * lx + dy * ly + dz * lz);
            float banda = 0.82f + 0.18f * sin(dy * 17.0f + sin(dy * 5.0f) * 1.5f);
            float k = luz * banda;
            pl.imagen.at<cv::Vec3b>(j, i) = cv::Vec3b(sat(120 * k), sat(185 * k), sat(232 * k));
            pl.mascara.at<uint8_t>(j, i) = 255;
        }
    }
}

void pintarPlaneta(cv::Mat &img, const Planeta &pl) {
    int x0 = ANCHO / 2 - pl.radio, y0 = ALTO / 2 - pl.radio;
    cv::Rect zona(x0, y0, pl.imagen.cols, pl.imagen.rows);
    cv::Rect visible = zona & cv::Rect(0, 0, ANCHO, ALTO);
    if (visible.empty()) return;
    cv::Rect local(visible.x - x0, visible.y - y0, visible.width, visible.height);
    pl.imagen(local).copyTo(img(visible), pl.mascara(local));
}

// ---------------------------------------------------------------- simulación

// Paso de física: cada partícula es independiente de las demás (sólo la atrae
// el centro), así que el bucle se reparte entre hilos sin condiciones de carrera.
void pasoFisica(vector<Particula> &ps, vector<Punto> &pts, const Config &c,
                const Fisica &f, Medidas &m) {
    const int n = (int)ps.size();
    const float dt = c.pausado ? 0.0f : c.dt;
    const float cx = ANCHO / 2.0f, cy = ALTO / 2.0f;
    const float zoom = c.zoom, incl = c.inclinacion;
    constexpr int BLOQUE = 4096;
    // Ganancia de brillo (en 1/256): con más partículas por píxel, cada una
    // aporta menos luz, para que la imagen no se queme al sumar.
    const int ganancia = (int)max(2.0f, min(256.0f, 256.0f * c.brillo * 160000.0f / max(1, n)));
    const int bloques = (n + BLOQUE - 1) / BLOQUE;

    double t0 = omp_get_wtime();
    #pragma omp parallel
    {
        const int id = omp_get_thread_num();
        double inicio = omp_get_wtime();

        // Se reparte por bloques de BLOQUE partículas: así "dynamic" no pide
        // trabajo partícula a partícula (sería carísimo).
        // schedule(runtime): el reparto se elige desde el panel (omp_set_schedule)
        #pragma omp for schedule(runtime) nowait
        for (int bloque = 0; bloque < bloques; bloque++) {
          const int fin = min(n, (bloque + 1) * BLOQUE);
          for (int i = bloque * BLOQUE; i < fin; i++) {
            Particula &p = ps[i];
            if (dt > 0) {
                float r2 = p.x * p.x + p.y * p.y + f.suavizado;
                float a;
                if (f.kepler) a = f.gm / (r2 * sqrt(r2));
                else a = f.v2 / r2;
                // Euler semi-implícito: primero velocidad, luego posición
                p.vx -= p.x * a * dt;
                p.vy -= p.y * a * dt;
                p.x += p.vx * dt;
                p.y += p.vy * dt;
            }
            Punto &q = pts[i];
            q.x = (int)(cx + p.x * zoom);
            q.y = (int)(cy + p.y * incl * zoom);
            q.r = (uint8_t)((p.r * ganancia) >> 8);
            q.g = (uint8_t)((p.g * ganancia) >> 8);
            q.b = (uint8_t)((p.b * ganancia) >> 8);
            q.tamano = p.tamano;
            q.capa = p.y < 0 ? 0 : 1;
          }
        }
        // nowait: cada hilo anota cuánto ha tardado él solo (se ve el desequilibrio)
        m.msHiloFisica[id] = (omp_get_wtime() - inicio) * 1000.0;
    }
    m.fisica = (omp_get_wtime() - t0) * 1000.0;
}

// Ordena las partículas por (capa, franja horizontal) con una ordenación por
// cuentas. Es SECUENCIAL a propósito: es la parte que no escala (Amdahl).
void clasificar(const vector<Punto> &pts, int franjas, vector<int> &offsets,
                vector<int> &indices) {
    const int n = (int)pts.size();
    const int cubos = 2 * franjas;
    offsets.assign(cubos + 1, 0);
    auto cubo = [&](const Punto &p) {
        return p.capa * franjas + min(franjas - 1, p.y * franjas / ALTO);
    };
    for (int i = 0; i < n; i++) {
        const Punto &p = pts[i];
        if ((unsigned)p.x >= ANCHO || (unsigned)p.y >= ALTO) continue;
        offsets[cubo(p) + 1]++;
    }
    for (int k = 1; k <= cubos; k++) offsets[k] += offsets[k - 1];
    indices.resize(offsets[cubos]);
    vector<int> cursor(offsets.begin(), offsets.end() - 1);
    for (int i = 0; i < n; i++) {
        const Punto &p = pts[i];
        if ((unsigned)p.x >= ANCHO || (unsigned)p.y >= ALTO) continue;
        indices[cursor[cubo(p)]++] = i;
    }
}

static inline void sumarPixel(cv::Mat &img, int x, int y, const Punto &p) {
    cv::Vec3b &px = img.ptr<cv::Vec3b>(y)[x];
    px[0] = (uint8_t)min(255, px[0] + p.b);   // OpenCV guarda BGR
    px[1] = (uint8_t)min(255, px[1] + p.g);
    px[2] = (uint8_t)min(255, px[2] + p.r);
}

// Pinta una capa. Cada franja la pinta UN solo hilo y sólo escribe dentro de
// ella, así que dos hilos nunca tocan el mismo píxel (sin cerrojos).
// Las franjas del centro tienen muchas más partículas: con "static" unos
// hilos acaban antes que otros; con "dynamic" se reparten mejor.
void pintarCapa(cv::Mat &img, const vector<Punto> &pts, const vector<int> &offsets,
                const vector<int> &indices, int capa, int franjas, Medidas &m) {
    #pragma omp parallel
    {
        const int id = omp_get_thread_num();
        double inicio = omp_get_wtime();
        long pintados = 0;

        #pragma omp for schedule(runtime) nowait
        for (int f = 0; f < franjas; f++) {
            int yMin = f * ALTO / franjas;
            int yMax = (f + 1) * ALTO / franjas;
            int k = capa * franjas + f;
            for (int j = offsets[k]; j < offsets[k + 1]; j++) {
                const Punto &p = pts[indices[j]];
                sumarPixel(img, p.x, p.y, p);
                if (p.tamano == 2) {
                    if (p.x > 0) sumarPixel(img, p.x - 1, p.y, p);
                    if (p.x < ANCHO - 1) sumarPixel(img, p.x + 1, p.y, p);
                    if (p.y > yMin) sumarPixel(img, p.x, p.y - 1, p);
                    if (p.y + 1 < yMax) sumarPixel(img, p.x, p.y + 1, p);
                }
                pintados++;
            }
        }
        m.msHiloRender[id] += (omp_get_wtime() - inicio) * 1000.0;
        m.puntosHiloRender[id] += pintados;
    }
}

// Un frame completo: física (paralela) + clasificar (secuencial) + pintar (paralelo).
void simularFrame(vector<Particula> &ps, vector<Punto> &pts, cv::Mat &img,
                  const cv::Mat &fondo, Planeta &planeta, const Config &c,
                  const Fisica &f, vector<int> &offsets, vector<int> &indices,
                  Medidas &m) {
    const int hilos = c.hilos;
    m.msHiloFisica.assign(hilos, 0);
    m.msHiloRender.assign(hilos, 0);
    m.puntosHiloRender.assign(hilos, 0);

    pasoFisica(ps, pts, c, f, m);

    double t = omp_get_wtime();
    // Franjas fijas (no dependen de los hilos): así la imagen sale idéntica con
    // 1 o con 32 hilos, y hay muchas más franjas que hilos para poder equilibrar.
    const int franjas = FRANJAS;
    clasificar(pts, franjas, offsets, indices);
    m.clasificar = (omp_get_wtime() - t) * 1000.0;

    t = omp_get_wtime();
    fondo.copyTo(img);
    pintarCapa(img, pts, offsets, indices, 0, franjas, m);
    if (f.planeta) {
        prepararPlaneta(planeta, f.radioPlaneta, c.zoom);
        pintarPlaneta(img, planeta);
    }
    pintarCapa(img, pts, offsets, indices, 1, franjas, m);
    m.render = (omp_get_wtime() - t) * 1000.0;
}

// Pone nombre a los hilos de OpenMP ("omp-0", "omp-1"...). Ese nombre lo ve
// el sistema operativo en /proc/<pid>/task/<tid>/comm, y también top -H o htop.
void nombrarHilos() {
    #pragma omp parallel
    {
        char nombre[16];
        snprintf(nombre, sizeof nombre, "omp-%d", omp_get_thread_num());
        pthread_setname_np(pthread_self(), nombre);
    }
}

void aplicarHilos(const Config &c) {
    omp_set_num_threads(c.hilos);
    omp_sched_t tipo = omp_sched_dynamic;
    if (c.reparto == "static") tipo = omp_sched_static;
    else if (c.reparto == "guided") tipo = omp_sched_guided;
    // chunk 0 = el valor por defecto de cada política (dynamic: 1 iteración)
    omp_set_schedule(tipo, 0);
    nombrarHilos();
}

// ---------------------------------------------------------------- salida binaria

bool enviar(char tipo, const void *datos, uint32_t n) {
    unsigned char cab[5] = {(unsigned char)tipo, (unsigned char)(n >> 24),
                            (unsigned char)(n >> 16), (unsigned char)(n >> 8),
                            (unsigned char)n};
    if (fwrite(cab, 1, 5, stdout) != 5) return false;
    if (n && fwrite(datos, 1, n, stdout) != n) return false;
    return fflush(stdout) == 0;
}

string listaJson(const vector<double> &v) {
    ostringstream o;
    o.setf(ios::fixed);
    o.precision(3);
    o << '[';
    for (size_t i = 0; i < v.size(); i++) o << (i ? "," : "") << v[i];
    o << ']';
    return o.str();
}

string listaJson(const vector<long> &v) {
    ostringstream o;
    o << '[';
    for (size_t i = 0; i < v.size(); i++) o << (i ? "," : "") << v[i];
    o << ']';
    return o.str();
}

string estadisticasJson(const Config &c, const Medidas &m, long frame, double fps,
                        int total, int hilosMax) {
    ostringstream o;
    o.setf(ios::fixed);
    o.precision(3);
    o << "{\"frame\":" << frame << ",\"fps\":" << fps << ",\"particulas\":" << total
      << ",\"hilos\":" << c.hilos << ",\"hilosMax\":" << hilosMax
      << ",\"reparto\":\"" << c.reparto << "\",\"escena\":\"" << c.escena
      << "\",\"dt\":" << c.dt << ",\"inclinacion\":" << c.inclinacion
      << ",\"zoom\":" << c.zoom << ",\"calidad\":" << c.calidad
      << ",\"fpsMax\":" << c.fpsMax << ",\"brillo\":" << c.brillo << ",\"pausado\":" << (c.pausado ? "true" : "false")
      << ",\"ms\":{\"fisica\":" << m.fisica << ",\"clasificar\":" << m.clasificar
      << ",\"render\":" << m.render << ",\"jpeg\":" << m.jpeg << ",\"total\":" << m.total
      << "},\"hilosFisica\":" << listaJson(m.msHiloFisica)
      << ",\"hilosRender\":" << listaJson(m.msHiloRender)
      << ",\"puntosRender\":" << listaJson(m.puntosHiloRender) << "}";
    return o.str();
}

// ---------------------------------------------------------------- comandos

// Hilo lector de stdin: el bucle principal no se puede quedar bloqueado en
// getline(), así que otro hilo lee y deja los comandos en una cola protegida.
mutex mtxComandos;
deque<string> comandos;
atomic<bool> stdinCerrado{false};

void lectorStdin() {
    pthread_setname_np(pthread_self(), "lector-stdin");
    string linea;
    while (getline(cin, linea)) {
        lock_guard<mutex> cerrojo(mtxComandos);
        comandos.push_back(linea);
    }
    stdinCerrado = true;   // el padre ha muerto o cerrado la tubería
}

template <typename T> T limitar(T v, T a, T b) { return max(a, min(b, v)); }

// Devuelve true si hay que regenerar las partículas.
bool aplicarComando(const string &linea, Config &c, int hilosMax, bool &salir) {
    istringstream in(linea);
    string cmd;
    in >> cmd;
    if (cmd == "hilos") { int v; if (in >> v) c.hilos = limitar(v, 1, hilosMax); }
    else if (cmd == "particulas") { int v; if (in >> v) { c.particulas = limitar(v, 1000, 6'000'000); return true; } }
    else if (cmd == "escena") { string v; if (in >> v && (v == "saturno" || v == "galaxia")) { c.escena = v; c.zoom = 1.0f; return true; } }
    else if (cmd == "reparto") { string v; if (in >> v && (v == "static" || v == "dynamic" || v == "guided")) c.reparto = v; }
    else if (cmd == "dt") { float v; if (in >> v) c.dt = limitar(v, 0.01f, 1.0f); }
    else if (cmd == "inclinacion") { float v; if (in >> v) c.inclinacion = limitar(v, 0.05f, 1.0f); }
    else if (cmd == "zoom") { float v; if (in >> v) c.zoom = limitar(v, 0.3f, 4.0f); }
    else if (cmd == "calidad") { int v; if (in >> v) c.calidad = limitar(v, 10, 100); }
    else if (cmd == "fps") { int v; if (in >> v) c.fpsMax = limitar(v, 0, 240); }
    else if (cmd == "brillo") { float v; if (in >> v) c.brillo = limitar(v, 0.2f, 5.0f); }
    else if (cmd == "pausa") { int v; if (in >> v) c.pausado = v != 0; }
    else if (cmd == "reiniciar") return true;
    else if (cmd == "salir") salir = true;
    else if (!cmd.empty()) cerr << "[motor] comando desconocido: " << linea << endl;
    return false;
}

// ---------------------------------------------------------------- modos

int modoStdio() {
    const int hilosMax = omp_get_num_procs();
    Config c;
    c.hilos = hilosMax;
    aplicarHilos(c);

    vector<Particula> ps;
    vector<Punto> pts;
    vector<int> offsets, indices;
    generar(ps, c, random_device{}());
    pts.resize(ps.size());
    Fisica f = fisicaDe(c.escena);

    cv::Mat fondo = crearFondo();
    cv::Mat img(ALTO, ANCHO, CV_8UC3);
    Planeta planeta;
    Medidas m;
    vector<uchar> jpeg;

    thread(lectorStdin).detach();
    cerr << "[motor] PID " << getpid() << ", " << hilosMax << " núcleos, "
         << ps.size() << " partículas" << endl;

    long frame = 0;
    double fps = 0, anterior = omp_get_wtime(), ultimaEstadistica = 0;
    bool salir = false;

    while (!salir && !stdinCerrado) {
        double inicio = omp_get_wtime();

        // 1. Comandos pendientes
        deque<string> pendientes;
        {
            lock_guard<mutex> cerrojo(mtxComandos);
            pendientes.swap(comandos);
        }
        bool regenerar = false;
        for (auto &linea : pendientes) regenerar |= aplicarComando(linea, c, hilosMax, salir);
        if (!pendientes.empty()) aplicarHilos(c);
        if (regenerar) {
            generar(ps, c, random_device{}());
            pts.resize(ps.size());
            f = fisicaDe(c.escena);
        }

        // 2. Simular y pintar
        simularFrame(ps, pts, img, fondo, planeta, c, f, offsets, indices, m);

        // 3. Comprimir y enviar al proceso padre
        double t = omp_get_wtime();
        cv::imencode(".jpg", img, jpeg, {cv::IMWRITE_JPEG_QUALITY, c.calidad});
        m.jpeg = (omp_get_wtime() - t) * 1000.0;
        m.total = (omp_get_wtime() - inicio) * 1000.0;
        if (!enviar('F', jpeg.data(), (uint32_t)jpeg.size())) break;

        double ahora = omp_get_wtime();
        double delta = ahora - anterior;
        anterior = ahora;
        if (delta > 0) fps = fps == 0 ? 1.0 / delta : fps * 0.9 + (1.0 / delta) * 0.1;
        frame++;

        if (ahora - ultimaEstadistica > 0.1) {
            ultimaEstadistica = ahora;
            string s = estadisticasJson(c, m, frame, fps, (int)ps.size(), hilosMax);
            if (!enviar('S', s.data(), (uint32_t)s.size())) break;
        }

        // 4. Limitar FPS para no quemar la CPU si no hace falta
        if (c.fpsMax > 0) {
            double espera = 1.0 / c.fpsMax - (omp_get_wtime() - inicio);
            if (espera > 0) this_thread::sleep_for(chrono::duration<double>(espera));
        }
    }
    cerr << "[motor] fin" << endl;
    return 0;
}

int modoBench(int n, int pasos, const string &escena) {
    const int hilosMax = omp_get_num_procs();
    vector<int> pruebas;
    for (int h = 1; h < hilosMax; h *= 2) pruebas.push_back(h);
    pruebas.push_back(hilosMax);

    Config c;
    c.escena = escena;
    c.particulas = n;
    Fisica f = fisicaDe(escena);
    cv::Mat fondo = crearFondo();
    cv::Mat img(ALTO, ANCHO, CV_8UC3);

    for (int h : pruebas) {
        c.hilos = h;
        aplicarHilos(c);
        vector<Particula> ps;
        generar(ps, c, 1234);   // misma semilla: mismas condiciones para todos
        vector<Punto> pts(ps.size());
        vector<int> offsets, indices;
        Planeta planeta;
        Medidas m, suma;
        for (int i = 0; i < 3; i++)   // calentamiento
            simularFrame(ps, pts, img, fondo, planeta, c, f, offsets, indices, m);
        for (int i = 0; i < pasos; i++) {
            simularFrame(ps, pts, img, fondo, planeta, c, f, offsets, indices, m);
            suma.fisica += m.fisica;
            suma.clasificar += m.clasificar;
            suma.render += m.render;
        }
        double fis = suma.fisica / pasos, cla = suma.clasificar / pasos, ren = suma.render / pasos;
        printf("{\"hilos\":%d,\"particulas\":%zu,\"fisica\":%.3f,\"clasificar\":%.3f,"
               "\"render\":%.3f,\"total\":%.3f}\n",
               h, ps.size(), fis, cla, ren, fis + cla + ren);
        fflush(stdout);
    }
    return 0;
}

int modoCaptura(const string &ruta, int pasos, const string &escena, int hilos) {
    Config c;
    c.escena = escena;
    c.hilos = hilos > 0 ? hilos : omp_get_num_procs();
    aplicarHilos(c);
    vector<Particula> ps;
    generar(ps, c, 42);
    vector<Punto> pts(ps.size());
    vector<int> offsets, indices;
    Fisica f = fisicaDe(escena);
    cv::Mat fondo = crearFondo(), img(ALTO, ANCHO, CV_8UC3);
    Planeta planeta;
    Medidas m;
    for (int i = 0; i < pasos; i++)
        simularFrame(ps, pts, img, fondo, planeta, c, f, offsets, indices, m);
    cv::imwrite(ruta, img);
    printf("{\"captura\":\"%s\",\"fisica\":%.3f,\"render\":%.3f}\n", ruta.c_str(), m.fisica, m.render);
    return 0;
}

int main(int argc, char **argv) {
    cv::setNumThreads(1);   // que OpenCV no lance sus propios hilos: los gestiona OpenMP
    string modo = argc > 1 ? argv[1] : "--stdio";

    if (modo == "--stdio") return modoStdio();
    if (modo == "--bench") {
        int n = argc > 2 ? atoi(argv[2]) : 1'200'000;
        int pasos = argc > 3 ? atoi(argv[3]) : 20;
        string escena = argc > 4 ? argv[4] : "saturno";
        return modoBench(limitar(n, 1000, 6'000'000), limitar(pasos, 1, 1000), escena);
    }
    if (modo == "--captura" && argc > 2) {
        int pasos = argc > 3 ? atoi(argv[3]) : 1;
        string escena = argc > 4 ? argv[4] : "saturno";
        int hilos = argc > 5 ? atoi(argv[5]) : 0;
        return modoCaptura(argv[2], max(1, pasos), escena, hilos);
    }
    cerr << "Uso: orbita [--stdio | --bench N PASOS ESCENA | --captura f.png PASOS ESCENA HILOS]\n";
    return 1;
}
