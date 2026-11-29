// Órbita · panel web
// Recibe el estado del motor por Server-Sent Events (/eventos), ve el vídeo
// como MJPEG (/stream) y manda comandos con fetch POST (/api/comando).

const $ = (sel) => document.querySelector(sel);
const PARTICULAS = [50e3, 100e3, 250e3, 500e3, 800e3, 1.2e6, 2e6, 3e6, 4e6, 6e6];

const ui = {
  estado: null,
  proceso: null,
  fase: "render",
  editando: new Set(),   // controles que el usuario está tocando: no se pisan
  bench: [],
};

// ---------------------------------------------------------------- utilidades

const fmt = {
  ms: (v) => (v == null ? "–" : v < 10 ? v.toFixed(2) : v.toFixed(1)) + " ms",
  num: (v) => v >= 1e6 ? (v / 1e6).toFixed(v % 1e6 ? 1 : 0) + " M" : v >= 1e3 ? Math.round(v / 1e3) + " k" : String(v),
  x: (v) => v.toFixed(2) + "×",
};

function aviso(texto) {
  const el = $("#aviso");
  el.textContent = texto;
  el.hidden = false;
  clearTimeout(aviso.t);
  aviso.t = setTimeout(() => (el.hidden = true), 4000);
}

async function comando(nombre, valor) {
  try {
    const r = await fetch("/api/comando", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ nombre, valor }),
    });
    if (!r.ok) aviso((await r.json()).error || "Error al enviar el comando");
  } catch {
    aviso("No hay conexión con el servidor");
  }
}

// Envía como mucho un comando cada 60 ms por control mientras se arrastra.
function limitado(fn, ms = 60) {
  let ultimo = 0, pendiente = null, t = null;
  return (...args) => {
    pendiente = args;
    const ahora = performance.now();
    if (ahora - ultimo >= ms) {
      ultimo = ahora;
      fn(...pendiente);
    } else {
      clearTimeout(t);
      t = setTimeout(() => { ultimo = performance.now(); fn(...pendiente); }, ms);
    }
  };
}

// ---------------------------------------------------------------- controles

const salidas = {
  dt: (v) => (+v).toFixed(2),
  inclinacion: (v) => (+v).toFixed(2),
  zoom: (v) => (+v).toFixed(2) + "×",
  brillo: (v) => (+v).toFixed(2) + "×",
  calidad: (v) => v + "%",
  fps: (v) => (+v === 0 ? "sin límite" : v),
  hilos: (v) => v,
};

document.querySelectorAll("input[type=range][data-comando]").forEach((input) => {
  const nombre = input.dataset.comando;
  const enviar = limitado((v) => comando(nombre, v));
  input.addEventListener("pointerdown", () => ui.editando.add(nombre));
  input.addEventListener("pointerup", () => setTimeout(() => ui.editando.delete(nombre), 400));
  input.addEventListener("input", () => {
    $("#o-" + nombre).textContent = salidas[nombre](input.value);
    enviar(input.value);
  });
});

const rPart = $("#r-particulas");
rPart.addEventListener("input", () => ($("#o-particulas").textContent = fmt.num(PARTICULAS[rPart.value])));
rPart.addEventListener("pointerdown", () => ui.editando.add("particulas"));
// Regenerar millones de partículas cuesta: sólo se manda al soltar.
rPart.addEventListener("change", () => {
  comando("particulas", PARTICULAS[rPart.value]);
  setTimeout(() => ui.editando.delete("particulas"), 600);
});

document.querySelectorAll(".segmentado[data-comando]").forEach((grupo) => {
  grupo.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    grupo.querySelectorAll("button").forEach((x) => x.classList.toggle("activo", x === b));
    comando(grupo.dataset.comando, b.dataset.valor);
  });
});

$("#s-fase").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  ui.fase = b.dataset.valor;
  $("#s-fase").querySelectorAll("button").forEach((x) => x.classList.toggle("activo", x === b));
  if (ui.estado) pintarHilosOmp(ui.estado);
});

const alternarPausa = () => ui.estado && comando("pausa", ui.estado.pausado ? 0 : 1);
$("#b-pausa").addEventListener("click", alternarPausa);
$("#b-reiniciar").addEventListener("click", () => comando("reiniciar"));
document.addEventListener("keydown", (e) => {
  if (e.code === "Space" && !["INPUT", "BUTTON"].includes(document.activeElement.tagName)) {
    e.preventDefault();
    alternarPausa();
  }
});

// Ratón sobre el visor: arrastrar cambia la inclinación, la rueda el zoom.
(() => {
  const lienzo = $("#lienzo");
  const enviarIncl = limitado((v) => comando("inclinacion", v));
  const enviarZoom = limitado((v) => comando("zoom", v));
  let arrastre = null;
  lienzo.addEventListener("pointerdown", (e) => {
    if (!ui.estado) return;
    arrastre = { y: e.clientY, base: ui.estado.inclinacion };
    ui.editando.add("inclinacion");
    lienzo.setPointerCapture(e.pointerId);
  });
  lienzo.addEventListener("pointermove", (e) => {
    if (!arrastre) return;
    const v = Math.min(1, Math.max(0.05, arrastre.base + (e.clientY - arrastre.y) / 300));
    $("#r-inclinacion").value = v;
    $("#o-inclinacion").textContent = v.toFixed(2);
    enviarIncl(v.toFixed(3));
  });
  lienzo.addEventListener("pointerup", () => {
    arrastre = null;
    setTimeout(() => ui.editando.delete("inclinacion"), 400);
  });
  lienzo.addEventListener("wheel", (e) => {
    if (!ui.estado) return;
    e.preventDefault();
    const actual = +$("#r-zoom").value;
    const v = Math.min(4, Math.max(0.3, actual * (e.deltaY < 0 ? 1.08 : 1 / 1.08)));
    $("#r-zoom").value = v;
    $("#o-zoom").textContent = v.toFixed(2) + "×";
    ui.editando.add("zoom");
    clearTimeout(lienzo.tz);
    lienzo.tz = setTimeout(() => ui.editando.delete("zoom"), 500);
    enviarZoom(v.toFixed(3));
  }, { passive: false });
})();

// ---------------------------------------------------------------- estado del motor

function sincronizarControles(s) {
  const rHilos = $("#r-hilos");
  rHilos.max = s.hilosMax;
  for (const nombre of ["hilos", "dt", "inclinacion", "zoom", "brillo", "calidad"]) {
    if (ui.editando.has(nombre)) continue;
    $("#r-" + nombre).value = s[nombre];
    $("#o-" + nombre).textContent = salidas[nombre](s[nombre]);
  }
  if (!ui.editando.has("fps")) {
    $("#r-fps").value = s.fpsMax;
    $("#o-fps").textContent = salidas.fps(s.fpsMax);
  }
  if (!ui.editando.has("particulas")) {
    let i = PARTICULAS.findIndex((p) => p >= s.particulas);
    rPart.value = i < 0 ? PARTICULAS.length - 1 : i;
    $("#o-particulas").textContent = fmt.num(s.particulas);
  }
  for (const [grupo, valor] of [["escena", s.escena], ["reparto", s.reparto]]) {
    document.querySelectorAll(`.segmentado[data-comando=${grupo}] button`)
      .forEach((b) => b.classList.toggle("activo", b.dataset.valor === valor));
  }
  $("#b-pausa").textContent = s.pausado ? "Reanudar" : "Pausa";
}

function pintarEstado(s) {
  ui.estado = s;
  sincronizarControles(s);
  $("#p-fps").textContent = s.fps.toFixed(0);
  $("#h-part").textContent = s.particulas.toLocaleString("es");
  $("#h-hilos").textContent = `${s.hilos} / ${s.hilosMax}`;
  $("#h-reparto").textContent = s.reparto;
  $("#h-frame").textContent = s.frame.toLocaleString("es");

  // Anatomía del frame: qué parte es paralela y cuál secuencial.
  const m = s.ms;
  const suma = m.fisica + m.clasificar + m.render + m.jpeg || 1;
  document.querySelectorAll("#barra-frame .seg").forEach((seg) => (seg.style.width = (100 * m[seg.dataset.k]) / suma + "%"));
  for (const k of ["fisica", "clasificar", "render", "jpeg"]) $("#a-" + k).textContent = fmt.ms(m[k]);
  $("#a-total").textContent = fmt.ms(suma);
  // Amdahl: aunque la parte paralela tardase 0 ms con infinitos hilos,
  // el frame nunca bajaría de lo que tarda la parte secuencial.
  const sec = m.clasificar + m.jpeg;
  $("#a-p").textContent = ((100 * sec) / suma).toFixed(0) + "%";
  $("#a-techo").textContent = fmt.x(suma / sec);

  pintarHilosOmp(s);
}

function pintarHilosOmp(s) {
  const tiempos = ui.fase === "render" ? s.hilosRender : s.hilosFisica;
  const max = Math.max(...tiempos, 1e-6);
  const cont = $("#barras-omp");
  if (cont.children.length !== tiempos.length) {
    cont.innerHTML = tiempos.map(() => '<div class="barra-hilo"><div></div></div>').join("");
  }
  tiempos.forEach((t, i) => {
    const barra = cont.children[i];
    barra.firstChild.style.height = (100 * t) / max + "%";
    const extra = ui.fase === "render" ? ` · ${s.puntosRender[i].toLocaleString("es")} partículas` : "";
    barra.title = `hilo ${i}: ${fmt.ms(t)}${extra}`;
  });
  const media = tiempos.reduce((a, b) => a + b, 0) / tiempos.length;
  $("#nota-omp").innerHTML =
    `Desequilibrio (máx/medio): <b>${(max / (media || 1)).toFixed(2)}</b>. ` +
    "Cada barra es lo que tardó un hilo en su parte del bucle (<code>nowait</code>). " +
    "Con 1,00 el reparto es perfecto.";
}

function pintarProceso(p) {
  ui.proceso = p;
  $("#p-pid").textContent = p.pid;
  $("#p-ppid").textContent = p.ppid;
  const pastilla = $("#p-estado");
  pastilla.classList.toggle("vivo", !p.congelado);
  pastilla.classList.toggle("congelado", p.congelado);
  pastilla.querySelector("span").textContent = p.congelado ? "Congelado (SIGSTOP)" : "Motor en marcha";
  $("#velo").hidden = !p.congelado;
  $("#so-resumen").textContent = `${p.hilos.length} hilos · ${p.cpu.toFixed(0)}% CPU · ${p.rss} MB`;

  const cont = $("#barras-so");
  if (cont.children.length !== p.hilos.length) {
    cont.innerHTML = p.hilos.map(() => '<div class="barra-hilo so"><div></div></div>').join("");
  }
  p.hilos.forEach((h, i) => {
    const barra = cont.children[i];
    barra.firstChild.style.height = Math.min(100, h.cpu) + "%";
    const tipo = h.tid === p.pid ? "principal" : h.nombre.startsWith("omp-") ? "omp"
      : h.nombre === "lector-stdin" ? "lector" : "otro";
    barra.className = `barra-hilo so ${tipo}` + (h.cpu < 1 ? " dormido" : "");
    const papel = { principal: "hilo principal = omp-0", omp: "hilo OpenMP", lector: "lee comandos de stdin", otro: "hilo de OpenCV (TBB)" }[tipo];
    barra.title = `${h.nombre} · TID ${h.tid} · ${papel} · estado ${h.estado} · ${h.cpu}% CPU`;
  });
}

// ---------------------------------------------------------------- benchmark

$("#b-bench").addEventListener("click", async () => {
  const s = ui.estado || {};
  const r = await fetch("/api/benchmark", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ particulas: s.particulas, escena: s.escena, pasos: +$("#b-pasos").value }),
  });
  if (!r.ok) aviso((await r.json()).error);
});

function pintarBench(evento) {
  const boton = $("#b-bench");
  if (evento.estado === "inicio") {
    ui.bench = [];
    boton.disabled = true;
    boton.textContent = "Midiendo…";
  } else if (evento.estado === "fila") {
    ui.bench.push(evento.fila);
  } else {
    boton.disabled = false;
    boton.textContent = "Medir 1 → N hilos";
    if (evento.estado === "error") aviso("Benchmark: " + evento.texto);
  }
  pintarTabla();
  pintarGrafica();
}

function pintarTabla() {
  const filas = ui.bench;
  if (!filas.length) return;
  const base = filas[0].total;
  const mejor = Math.min(...filas.map((f) => f.total));
  $("#tabla tbody").innerHTML = filas.map((f) => {
    const sp = base / f.total;
    return `<tr class="${f.total === mejor ? "mejor" : ""}">
      <td>${f.hilos}</td><td>${f.fisica.toFixed(2)}</td><td>${f.clasificar.toFixed(2)}</td>
      <td>${f.render.toFixed(2)}</td><td>${f.total.toFixed(2)}</td>
      <td>${fmt.x(sp)}</td><td>${((100 * sp) / f.hilos).toFixed(0)}%</td></tr>`;
  }).join("");
}

function pintarGrafica() {
  const svg = $("#grafica");
  const filas = ui.bench;
  const W = 560, H = 260, M = { i: 44, d: 16, a: 16, b: 34 };
  if (!filas.length) {
    svg.innerHTML = `<text x="${W / 2}" y="${H / 2}" text-anchor="middle">La gráfica de speedup aparecerá aquí</text>`;
    return;
  }
  const maxH = Math.max(...filas.map((f) => f.hilos), 2);
  const sp = filas.map((f) => filas[0].total / f.total);
  const spF = filas.map((f) => filas[0].fisica / f.fisica);
  const maxY = Math.max(4, Math.ceil(Math.max(...sp, ...spF) * 1.2));
  const x = (h) => M.i + (Math.log2(h) / Math.log2(maxH)) * (W - M.i - M.d);
  const y = (v) => H - M.b - ((v - 0) / maxY) * (H - M.a - M.b);
  let html = "";
  for (let v = 0; v <= maxY; v += Math.ceil(maxY / 5)) {
    html += `<line class="rejilla-g" x1="${M.i}" x2="${W - M.d}" y1="${y(v)}" y2="${y(v)}"/>`;
    html += `<text x="${M.i - 8}" y="${y(v) + 4}" text-anchor="end">${v}×</text>`;
  }
  for (let h = 1; h <= maxH; h *= 2) html += `<text x="${x(h)}" y="${H - 12}" text-anchor="middle">${h}</text>`;
  html += `<text x="${W - M.d}" y="${H - 1}" text-anchor="end">hilos →</text>`;
  html += `<line class="eje" x1="${M.i}" x2="${W - M.d}" y1="${y(0)}" y2="${y(0)}"/>`;
  // Ideal: speedup = hilos (recortado al alto de la gráfica)
  const ideal = [];
  for (let h = 1; h <= maxH; h *= 1.25) ideal.push(`${x(h)},${y(Math.min(h, maxY))}`);
  html += `<polyline class="ideal" points="${ideal.join(" ")}"/>`;
  html += `<polyline class="fis" points="${filas.map((f, i) => `${x(f.hilos)},${y(spF[i])}`).join(" ")}"/>`;
  html += `<polyline class="real" points="${filas.map((f, i) => `${x(f.hilos)},${y(sp[i])}`).join(" ")}"/>`;
  html += filas.map((f, i) => `<circle cx="${x(f.hilos)}" cy="${y(sp[i])}" r="3.5"><title>${f.hilos} hilos: ${fmt.x(sp[i])}</title></circle>`).join("");
  html += `<text x="${M.i + 8}" y="${M.a + 10}" style="fill:var(--tenue)">- - ideal</text>`;
  html += `<text x="${M.i + 8}" y="${M.a + 26}" style="fill:var(--par)">── sólo física</text>`;
  html += `<text x="${M.i + 8}" y="${M.a + 42}" style="fill:var(--acento)">── frame completo</text>`;
  svg.innerHTML = html;
}

// ---------------------------------------------------------------- conexión

function conectar() {
  const fuente = new EventSource("/eventos");
  fuente.addEventListener("estado", (e) => pintarEstado(JSON.parse(e.data)));
  fuente.addEventListener("proceso", (e) => pintarProceso(JSON.parse(e.data)));
  fuente.addEventListener("bench", (e) => pintarBench(JSON.parse(e.data)));
  fuente.addEventListener("aviso", (e) => aviso(JSON.parse(e.data).texto));
  fuente.onerror = () => {
    const p = $("#p-estado");
    p.classList.remove("vivo", "congelado");
    p.querySelector("span").textContent = "Sin conexión…";
  };
  fuente.onopen = () => {
    // Si el servidor se reinició, el MJPEG se cortó: se vuelve a pedir.
    $("#stream").src = "/stream?" + Date.now();
  };
}

pintarGrafica();
fetch("/api/estado").then((r) => r.json()).then((d) => {
  if (d.bench && d.bench.length) { ui.bench = d.bench; pintarTabla(); pintarGrafica(); }
});
conectar();
