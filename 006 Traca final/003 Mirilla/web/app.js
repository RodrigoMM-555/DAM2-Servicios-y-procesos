// Mirilla · panel web
// Un WebSocket como VISOR recibe todas las cámaras: mensajes de texto (JSON
// con el estado) y binarios (frames). Otro WebSocket como EMISOR manda la
// webcam de este navegador.
//
// Frame binario que llega:  [2 bytes id cámara][8 bytes marca (ms)][JPEG]
// Frame binario que se envía:                  [8 bytes marca (ms)][JPEG]

const $ = (sel) => document.querySelector(sel);
const info = { ip: location.hostname, tcp: 5001, ws: 8766, http: location.port };
const celdas = new Map();   // id cámara → { el, ctx, decodificando, pendiente, ... }

// ---------------------------------------------------------------- utilidades

function aviso(texto) {
  const el = $("#aviso");
  el.textContent = texto;
  el.hidden = false;
  clearTimeout(aviso.t);
  aviso.t = setTimeout(() => (el.hidden = true), 3500);
}

const dosCifras = (n) => String(n).padStart(2, "0");
function horaDe(ms, conFecha = false) {
  const d = new Date(ms);
  const h = `${dosCifras(d.getHours())}:${dosCifras(d.getMinutes())}:${dosCifras(d.getSeconds())}`;
  return conFecha ? `${d.getFullYear()}-${dosCifras(d.getMonth() + 1)}-${dosCifras(d.getDate())} ${h}` : h;
}
function duracion(desdeMs) {
  const s = Math.max(0, Math.floor((Date.now() - desdeMs) / 1000));
  if (s < 60) return s + " s";
  if (s < 3600) return Math.floor(s / 60) + " min";
  return Math.floor(s / 3600) + " h " + (Math.floor(s / 60) % 60) + " min";
}
const escapar = (t) => String(t).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);

setInterval(() => ($("#hora").textContent = horaDe(Date.now(), true)), 1000);

// ---------------------------------------------------------------- comandos de ayuda

function pintarComandos() {
  const lineas = [
    `python3 emisor.py ${info.ip} --nombre Salón`,
    `python3 emisor.py ${info.ip} --prueba --nombre "Cámara falsa"`,
  ];
  const html = lineas.map((l) => `<div class="comando"><code>${escapar(l)}</code><button type="button">copiar</button></div>`).join("");
  for (const sel of ["#comandos", "#comandos-vacio"]) $(sel).innerHTML = html;
  document.querySelectorAll(".ip").forEach((el) => (el.textContent = info.ip));
}

document.addEventListener("click", async (e) => {
  const b = e.target.closest(".comando button");
  if (!b) return;
  const texto = b.previousElementSibling.textContent;
  try {
    await navigator.clipboard.writeText(texto);
    aviso("Copiado");
  } catch {
    aviso("Cópialo a mano: " + texto);
  }
});

// ---------------------------------------------------------------- mosaico

$("#disposicion").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  $("#disposicion").querySelectorAll("button").forEach((x) => x.classList.toggle("activo", x === b));
  $("#mosaico").dataset.columnas = b.dataset.valor;
});

function quitarFoco() {
  $("#mosaico").classList.remove("con-foco");
  celdas.forEach((c) => c.el.classList.remove("foco"));
}
document.addEventListener("keydown", (e) => e.key === "Escape" && quitarFoco());

function crearCelda(cam) {
  const el = $("#plantilla-celda").content.firstElementChild.cloneNode(true);
  const celda = {
    el, id: cam.id, ctx: el.querySelector("canvas").getContext("2d"),
    decodificando: false, pendiente: null, ultimoJpeg: null,
    llegadas: [], latencia: null, ultimoFrame: 0, info: cam,
  };
  el.querySelector(".id").textContent = "#" + cam.id;
  el.querySelector("[data-accion=mjpeg]").href = `/camara/${cam.id}.mjpg`;
  el.addEventListener("click", (e) => {
    const accion = e.target.closest("[data-accion]")?.dataset.accion;
    if (accion === "foco") {
      const ya = el.classList.contains("foco");
      quitarFoco();
      if (!ya) {
        el.classList.add("foco");
        $("#mosaico").classList.add("con-foco");
      }
    } else if (accion === "foto" && celda.ultimoJpeg) {
      const a = document.createElement("a");
      a.href = URL.createObjectURL(celda.ultimoJpeg);
      a.download = `mirilla-${cam.nombre}-${horaDe(Date.now()).replaceAll(":", "")}.jpg`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    }
  });
  el.addEventListener("dblclick", () => el.querySelector("[data-accion=foco]").click());
  el.classList.add("perdida");
  $("#mosaico").appendChild(el);
  celdas.set(cam.id, celda);
  return celda;
}

function actualizarCeldas(camaras) {
  const ids = new Set(camaras.map((c) => c.id));
  for (const [id, celda] of celdas) {
    if (!ids.has(id)) {
      if (celda.el.classList.contains("foco")) quitarFoco();
      celda.el.remove();
      celdas.delete(id);
    }
  }
  for (const cam of camaras) {
    const celda = celdas.get(cam.id) || crearCelda(cam);
    celda.info = cam;
    const el = celda.el;
    el.querySelector(".txt").textContent = cam.nombre;
    const origen = el.querySelector(".origen");
    origen.textContent = cam.origen.toUpperCase();
    origen.className = "origen " + cam.origen;
    origen.title = cam.origen === "tcp" ? "Emisor Python por socket TCP" : "Navegador por WebSocket";
  }
  $("#vacio").hidden = camaras.length > 0;
}

// Pintar un frame. Decodificar un JPEG es asíncrono: si llegan frames
// mientras se decodifica el anterior, sólo se guarda el último (los demás se
// descartan). Así el navegador nunca acumula retraso.
function recibirFrame(buffer) {
  const vista = new DataView(buffer);
  const id = vista.getUint16(0);
  const marca = vista.getFloat64(2);
  const celda = celdas.get(id);
  if (!celda) return;
  celda.pendiente = { marca, jpeg: new Blob([new Uint8Array(buffer, 10)], { type: "image/jpeg" }) };
  if (!celda.decodificando) pintarPendiente(celda);
}

async function pintarPendiente(celda) {
  celda.decodificando = true;
  while (celda.pendiente) {
    const { marca, jpeg } = celda.pendiente;
    celda.pendiente = null;
    try {
      const imagen = await createImageBitmap(jpeg);
      const lienzo = celda.ctx.canvas;
      if (lienzo.width !== imagen.width || lienzo.height !== imagen.height) {
        lienzo.width = imagen.width;
        lienzo.height = imagen.height;
      }
      celda.ctx.drawImage(imagen, 0, 0);
      imagen.close();
      const ahora = Date.now();
      celda.ultimoJpeg = jpeg;
      celda.ultimoFrame = ahora;
      celda.llegadas.push(ahora);
      const lat = Math.max(0, ahora - marca);
      celda.latencia = celda.latencia == null ? lat : celda.latencia * 0.9 + lat * 0.1;
      celda.el.querySelector(".sello").textContent = horaDe(marca, true);
      celda.el.classList.remove("perdida");
    } catch {
      /* JPEG corrupto: se ignora */
    }
  }
  celda.decodificando = false;
}

// Datos de cada celda, 4 veces por segundo
setInterval(() => {
  const ahora = Date.now();
  for (const celda of celdas.values()) {
    celda.llegadas = celda.llegadas.filter((t) => ahora - t < 2000);
    const fps = celda.llegadas.length / 2;
    const cam = celda.info;
    const partes = [`${fps.toFixed(0)} fps`];
    if (cam.kbps != null) partes.push(cam.kbps >= 1000 ? (cam.kbps / 1000).toFixed(1) + " Mbps" : cam.kbps + " kbps");
    if (celda.latencia != null) partes.push(Math.round(celda.latencia) + " ms");
    if (cam.ancho) partes.push(`${cam.ancho}×${cam.alto}`);
    celda.el.querySelector(".datos").textContent = partes.join(" · ");
    celda.el.querySelector(".datos").title =
      "fps pintados aquí · tráfico de la cámara · latencia captura→pantalla · resolución";
    celda.el.classList.toggle("perdida", ahora - celda.ultimoFrame > 3000);
  }
}, 250);

// ---------------------------------------------------------------- estado de la central

function pintarEstado(e) {
  actualizarCeldas(e.camaras);
  $("#p-camaras").textContent = e.camaras.length;
  $("#p-visores").textContent = e.visores.length;
  const kbps = e.camaras.reduce((s, c) => s + c.kbps, 0);
  $("#p-trafico").textContent = (kbps / 1000).toFixed(1);

  const filas = [
    ...e.camaras.map((c) => ({ tipo: c.origen, etiqueta: c.origen, nombre: `#${c.id} ${c.nombre}`, dir: c.direccion, desde: c.desde })),
    ...e.visores.map((v) => ({ tipo: "visor", etiqueta: v.tipo === "navegador" ? "visor" : v.tipo === "mjpeg" ? "mjpeg" : "recep", nombre: v.tipo, dir: v.direccion, desde: v.desde })),
  ];
  $("#conexiones").innerHTML = filas.length
    ? filas.map((f) => `<li><span class="tipo ${f.tipo}">${f.etiqueta}</span>
        <span><div>${escapar(f.nombre)}</div><div class="dir">${escapar(f.dir)}</div></span>
        <span class="tiempo">${duracion(f.desde)}</span></li>`).join("")
    : '<li class="tenue">Nadie conectado</li>';

  $("#registro").innerHTML = e.registro.slice().reverse()
    .map((r) => `<li><time>${horaDe(r.hora)}</time><span>${escapar(r.texto)}</span></li>`).join("");
}

// ---------------------------------------------------------------- conexión como visor

let espera = 1000;
function conectarVisor() {
  const ws = new WebSocket(`ws://${location.hostname}:${info.ws}`);
  ws.binaryType = "arraybuffer";
  const pastilla = $("#p-conexion");
  ws.onopen = () => {
    espera = 1000;
    ws.send(JSON.stringify({ rol: "visor" }));
    pastilla.className = "pastilla ok";
    pastilla.querySelector("span").textContent = "Conectado";
  };
  ws.onmessage = (ev) => {
    if (typeof ev.data !== "string") return recibirFrame(ev.data);
    const m = JSON.parse(ev.data);
    if (m.tipo === "estado") pintarEstado(m);
    else if (m.tipo === "error") aviso(m.error);
  };
  ws.onclose = () => {
    pastilla.className = "pastilla mal";
    pastilla.querySelector("span").textContent = `Reconectando en ${espera / 1000} s…`;
    setTimeout(conectarVisor, espera);
    espera = Math.min(10000, espera * 2);   // espera exponencial
  };
}

// ---------------------------------------------------------------- emitir desde el navegador

const emision = { ws: null, stream: null, temporizador: null, enviados: [], bytes: 0, saltados: 0 };
const dialogo = $("#emision");

$("#b-emitir").addEventListener("click", () => {
  dialogo.showModal();
  if (!navigator.mediaDevices?.getUserMedia) {
    const alerta = $("#emision-alerta");
    alerta.hidden = false;
    alerta.innerHTML = "El navegador sólo deja usar la cámara en <b>https</b> o en <b>localhost</b>. " +
      `Desde otro equipo abre el panel como <code>localhost</code> en ese equipo, o usa <code>emisor.py</code>.`;
    $("#b-empezar").disabled = true;
  }
});
$("#e-fps").addEventListener("input", (e) => ($("#o-fps").textContent = e.target.value));
$("#e-cal").addEventListener("input", (e) => ($("#o-cal").textContent = e.target.value + "%"));
$("#b-empezar").addEventListener("click", () => (emision.ws ? pararEmision() : empezarEmision()));

async function empezarEmision() {
  const ancho = +$("#e-res").value;
  const alto = ancho === 1280 ? 720 : (ancho * 3) / 4;
  try {
    emision.stream = await navigator.mediaDevices.getUserMedia({
      video: { width: { ideal: ancho }, height: { ideal: alto } }, audio: false,
    });
  } catch (error) {
    aviso("No se pudo abrir la cámara: " + error.message);
    return;
  }
  const video = $("#previa");
  video.srcObject = emision.stream;
  await video.play();

  const ws = new WebSocket(`ws://${location.hostname}:${info.ws}`);
  emision.ws = ws;
  ws.onopen = () => ws.send(JSON.stringify({ rol: "emisor", nombre: $("#e-nombre").value }));
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    if (m.tipo === "bienvenida") {
      $("#emision-estado").textContent = `● EMITIENDO como cámara #${m.id}`;
      $("#emision-estado").classList.add("emitiendo");
      bucleEmision(video, ancho, alto);
    } else if (m.tipo === "error") {
      aviso(m.error);
      pararEmision();
    }
  };
  ws.onclose = () => emision.ws === ws && pararEmision();
  const boton = $("#b-empezar");
  boton.classList.add("parar");
  boton.lastChild.textContent = "Dejar de emitir";
  $("#b-emitir").classList.add("parar");
}

function bucleEmision(video, ancho, alto) {
  const lienzo = document.createElement("canvas");
  lienzo.width = ancho;
  lienzo.height = alto;
  const ctx = lienzo.getContext("2d");
  const tic = () => {
    const ws = emision.ws;
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    emision.temporizador = setTimeout(tic, 1000 / +$("#e-fps").value);
    // Control de flujo: si aún quedan bytes sin salir por la red, este
    // frame se salta en vez de amontonarlo (si no, el retraso crecería).
    if (ws.bufferedAmount > 256 * 1024) {
      emision.saltados++;
      return;
    }
    const marca = Date.now();
    ctx.drawImage(video, 0, 0, ancho, alto);
    lienzo.toBlob(async (blob) => {
      if (!blob || ws.readyState !== WebSocket.OPEN) return;
      const jpeg = new Uint8Array(await blob.arrayBuffer());
      const datos = new Uint8Array(8 + jpeg.length);
      new DataView(datos.buffer).setFloat64(0, marca);   // big-endian, como en Python
      datos.set(jpeg, 8);
      ws.send(datos);
      emision.enviados.push(Date.now());
      emision.bytes = emision.bytes * 0.8 + jpeg.length * 0.2;
    }, "image/jpeg", +$("#e-cal").value / 100);
  };
  tic();
}

function pararEmision() {
  clearTimeout(emision.temporizador);
  const ws = emision.ws;
  emision.ws = null;
  if (ws && ws.readyState <= WebSocket.OPEN) ws.close();
  emision.stream?.getTracks().forEach((t) => t.stop());
  emision.stream = null;
  $("#previa").srcObject = null;
  $("#emision-estado").textContent = "Sin emitir";
  $("#emision-estado").classList.remove("emitiendo");
  const boton = $("#b-empezar");
  boton.classList.remove("parar");
  boton.lastChild.textContent = "Empezar a emitir";
  $("#b-emitir").classList.remove("parar");
}

setInterval(() => {
  const ahora = Date.now();
  emision.enviados = emision.enviados.filter((t) => ahora - t < 2000);
  $("#m-fps").textContent = emision.ws ? (emision.enviados.length / 2).toFixed(1) : "–";
  $("#m-kb").textContent = emision.ws ? (emision.bytes / 1024).toFixed(1) : "–";
  $("#m-bufer").textContent = emision.ws ? (emision.ws.bufferedAmount / 1024).toFixed(0) : "–";
  $("#m-saltados").textContent = emision.saltados;
}, 500);

// ---------------------------------------------------------------- arranque

fetch("/api/info")
  .then((r) => r.json())
  .then((d) => Object.assign(info, d))
  .catch(() => {})
  .finally(() => {
    pintarComandos();
    conectarVisor();
  });
