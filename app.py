import asyncio
import base64
import re
import json
import os
from typing import List, Optional
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from google import genai
from google.genai import types
import mysql.connector
import httpx
import requests

load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"))

app = FastAPI(title="Motor Central IA - Euroaberturas")
client = genai.Client()

# --- MIDDLEWARE CORS ---
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# --- LOGIN DEL PANEL ---
# Hoy el panel, el tablero y sus APIs (chats con nombres y telefonos, enviar mensajes por WhatsApp)
# quedan abiertos a cualquiera que tenga la URL. Con ADMIN_USER y ADMIN_PASS en .env se protegen.
import secrets
from fastapi.responses import Response

ADMIN_USER = os.getenv("ADMIN_USER", "admin")
ADMIN_PASS = os.getenv("ADMIN_PASS", "")
_PREFIJO = "/bot_euroaberturas"
_PUBLICAS_GET = {"/", "/index.html"}
_PUBLICAS_POST = {
    "/", "/index.html", "/api/motor-ia", "/motor-ia", "/chat", "/api/chat", "",
    "/api/motor-ia/feedback", "/feedback", "/motor-ia/feedback",
}

def _ruta_publica(metodo, ruta):
    if ruta.startswith(_PREFIJO):
        ruta = ruta[len(_PREFIJO):]
    if ruta.startswith("/webhook"):
        return True
    sin_barra = ruta.rstrip("/") if ruta != "/" else ruta
    if metodo == "GET" and ruta in _PUBLICAS_GET:
        return True
    if metodo == "POST" and (ruta in _PUBLICAS_POST or sin_barra in _PUBLICAS_POST):
        return True
    return metodo == "OPTIONS"

@app.middleware("http")
async def login_panel(request: Request, call_next):
    if not ADMIN_PASS or _ruta_publica(request.method, request.url.path):
        return await call_next(request)
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("basic "):
        try:
            usuario, _, clave = base64.b64decode(auth[6:]).decode("utf-8").partition(":")
            if secrets.compare_digest(usuario, ADMIN_USER) and secrets.compare_digest(clave, ADMIN_PASS):
                return await call_next(request)
        except Exception:
            pass
    return Response("Acceso restringido", status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="Panel Euroaberturas", charset="UTF-8"'})

TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
EVOLUTION_API_URL = os.getenv("EVOLUTION_API_URL", "http://127.0.0.1:8085")
EVOLUTION_API_KEY = os.getenv("EVOLUTION_API_KEY", "")
INSTANCE_NAME = "euroaberturas"

# --- BRIDGE DIPA (WhatsApp) ---
# Si BRIDGE_API_KEY esta definida, se usa el bridge en lugar de Evolution directo.
BRIDGE_URL = os.getenv("BRIDGE_URL", "https://bot.dipa.ar/bridge").rstrip("/")
BRIDGE_API_KEY = os.getenv("BRIDGE_API_KEY", "")
BRIDGE_INSTANCE = os.getenv("BRIDGE_INSTANCE", "euroaberturas")
BRIDGE_WEBHOOK_URL = os.getenv("BRIDGE_WEBHOOK_URL", "")  # URL publica (o interna) de /webhook/whatsapp

# Si es 1, el bot NUNCA responde por WhatsApp (solo guarda todo para analisis).
WHATSAPP_SOLO_ESCUCHA = os.getenv("WHATSAPP_SOLO_ESCUCHA", "0") == "1"

# Multimedia: se guarda en disco. MEDIA_ANALISIS=1 transcribe audios / describe imagenes con Gemini.
import base64, uuid, mimetypes
from datetime import datetime, timedelta
MEDIA_DIR = os.getenv("MEDIA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "media"))
MEDIA_ANALISIS = os.getenv("MEDIA_ANALISIS", "0") == "1"
MEDIA_MAX_BYTES = 25 * 1024 * 1024
MEDIA_TIPOS = ("imageMessage", "videoMessage", "audioMessage", "documentMessage", "stickerMessage")

def _bridge_headers():
    return {"Authorization": f"Bearer {BRIDGE_API_KEY}", "Content-Type": "application/json"}

# Modelo de Gemini configurable desde .env (si Google retira uno, se cambia sin tocar codigo)
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")

# Ultimo aviso que mando WhatsApp (Evolution/bridge) al webhook, para ver en /api/salud si se corto
ULTIMO_WEBHOOK = {"fecha": None, "evento": None, "error": None}

# Ultimo error de la IA, para verlo desde /api/salud sin entrar al servidor
ULTIMO_ERROR_IA = {"fecha": None, "detalle": None}

# Texto que ve el cliente del chat web si la IA no puede contestar
RESPALDO_WEB = os.getenv(
    "RESPALDO_WEB",
    "Disculpá, en este momento no puedo responderte. Escribinos por WhatsApp al +54 9 341 362 4798 "
    "o a contacto@euroaberturas.com y te atendemos (lunes a viernes de 8 a 17 hs).",
)

def cargar_prompt_sistema():
    path = os.getenv("PROMPT_PATH") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompt.txt")
    if not os.path.exists(path):
        path = "/var/www/dipa/bot_euroaberturas/prompt.txt"
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    return "Sos el asistente virtual de Euroaberturas. Atendé con amabilidad."

def get_db():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST", "127.0.0.1"),
        user=os.getenv("DB_USER", ""),
        password=os.getenv("DB_PASSWORD", ""),
        database=os.getenv("DB_NAME", "bot_euroaberturas"),
        use_pure=True
    )

def init_log_table():
    """Registro crudo de TODO lo que entra y sale (para analisis)."""
    try:
        db = get_db()
        c = db.cursor()
        c.execute("""CREATE TABLE IF NOT EXISTS mensajes_log (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            fecha TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            canal VARCHAR(30),
            instancia VARCHAR(80),
            session_id VARCHAR(80),
            es_grupo TINYINT(1) DEFAULT 0,
            direccion VARCHAR(20),
            tipo VARCHAR(40),
            texto MEDIUMTEXT,
            push_name VARCHAR(120),
            wa_message_id VARCHAR(120),
            raw LONGTEXT,
            UNIQUE KEY uq_wa (wa_message_id),
            KEY ix_sess (session_id, fecha)
        ) CHARACTER SET utf8mb4""")
        db.commit()
        for col in ("archivo VARCHAR(255)", "mime VARCHAR(100)", "analisis MEDIUMTEXT"):
            try:
                c.execute(f"ALTER TABLE mensajes_log ADD COLUMN {col}")
                db.commit()
            except Exception:
                pass  # ya existe
        # La tabla mensajes (panel) necesita fecha/hora. Se agrega si no hay ninguna columna de fecha.
        try:
            c.execute("""SELECT COUNT(*) FROM information_schema.COLUMNS
                         WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'mensajes'
                         AND DATA_TYPE IN ('datetime','timestamp')""")
            if c.fetchone()[0] == 0:
                c.execute("ALTER TABLE mensajes ADD COLUMN fecha DATETIME NULL")
                c.execute("ALTER TABLE mensajes MODIFY fecha DATETIME NULL DEFAULT CURRENT_TIMESTAMP")
                db.commit()
                print("✅ Columna mensajes.fecha creada")
        except Exception as e:
            print(f"❌ No se pudo preparar mensajes.fecha: {e}")
        c.close(); db.close()
        os.makedirs(MEDIA_DIR, exist_ok=True)
    except Exception as e:
        print(f"❌ No se pudo crear mensajes_log: {e}")

_WA_INFO = {
    "imageMessage": b"WhatsApp Image Keys", "stickerMessage": b"WhatsApp Image Keys",
    "videoMessage": b"WhatsApp Video Keys", "audioMessage": b"WhatsApp Audio Keys",
    "documentMessage": b"WhatsApp Document Keys",
}

def _clave_bytes(v):
    if isinstance(v, dict):
        return bytes(v[k] for k in sorted(v, key=lambda x: int(x)))
    if isinstance(v, str):
        return base64.b64decode(v)
    return bytes(v)

def descifrar_media_whatsapp(tipo, sub):
    """Baja el .enc de WhatsApp y lo descifra con la mediaKey (AES-256-CBC + HKDF)."""
    from cryptography.hazmat.primitives import hashes, padding
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    url = sub.get("url")
    if not url or not sub.get("mediaKey"):
        return None
    enc = requests.get(url, timeout=30).content
    if len(enc) > MEDIA_MAX_BYTES * 2:
        return None
    clave = HKDF(algorithm=hashes.SHA256(), length=112, salt=None, info=_WA_INFO[tipo]).derive(_clave_bytes(sub["mediaKey"]))
    iv, cipher_key = clave[:16], clave[16:48]
    cuerpo = enc[:-10]  # los ultimos 10 bytes son el MAC
    dec = Cipher(algorithms.AES(cipher_key), modes.CBC(iv)).decryptor()
    plano = dec.update(cuerpo) + dec.finalize()
    unp = padding.PKCS7(128).unpadder()
    return unp.update(plano) + unp.finalize()

def extraer_media(msg_data, message_content):
    """Devuelve (nombre_archivo, mime, bytes) si el mensaje trae multimedia en base64."""
    try:
        for k in MEDIA_TIPOS:
            sub = message_content.get(k)
            if not sub:
                continue
            b64 = message_content.get("base64") or msg_data.get("base64") or sub.get("base64")
            if b64:
                if "," in b64[:80]:
                    b64 = b64.split(",", 1)[1]
                datos = base64.b64decode(b64)
            else:
                datos = descifrar_media_whatsapp(k, sub)
            if not datos:
                return None
            if len(datos) > MEDIA_MAX_BYTES:
                return None
            mime = (sub.get("mimetype") or "application/octet-stream").split(";")[0]
            ext = mimetypes.guess_extension(mime) or ".bin"
            if mime.startswith("audio/ogg"):
                ext = ".ogg"
            nombre = f"{uuid.uuid4().hex}{ext}"
            with open(os.path.join(MEDIA_DIR, nombre), "wb") as f:
                f.write(datos)
            return nombre, mime, datos
    except Exception as e:
        print(f"❌ Error extrayendo media: {e}")
    return None

def analizar_media_sync(wa_id, mime, datos):
    """Transcribe audio / describe imagen o PDF con Gemini y lo guarda en mensajes_log.analisis."""
    try:
        if mime.startswith("audio/"):
            pedido = "Transcribi este audio en español, literal. Solo el texto."
        elif mime.startswith("image/") or mime == "application/pdf":
            pedido = "Describi brevemente este contenido y transcribi cualquier texto visible, en español."
        else:
            return
        r = client.models.generate_content(
            model=GEMINI_MODEL,
            contents=[types.Content(role="user", parts=[
                types.Part.from_text(text=pedido),
                types.Part.from_bytes(data=datos, mime_type=mime)])],
        )
        db = get_db(); c = db.cursor()
        c.execute("UPDATE mensajes_log SET analisis=%s WHERE wa_message_id=%s", (r.text, wa_id))
        db.commit(); c.close(); db.close()
    except Exception as e:
        print(f"❌ Error analizando media: {e}")

def log_mensaje(canal, instancia, session_id, direccion, tipo, texto,
                es_grupo=0, push_name=None, wa_id=None, raw=None, archivo=None, mime=None):
    try:
        db = get_db()
        c = db.cursor()
        c.execute(
            "INSERT IGNORE INTO mensajes_log (canal, instancia, session_id, es_grupo, direccion, tipo, texto, push_name, wa_message_id, raw, archivo, mime) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (canal, instancia, session_id, es_grupo, direccion, tipo, texto, push_name, wa_id,
             json.dumps(raw, ensure_ascii=False) if raw is not None else None, archivo, mime)
        )
        db.commit(); c.close(); db.close()
    except Exception as e:
        print(f"❌ Error log_mensaje: {e}")

init_log_table()

def unificar_lid(lid_id, telefono):
    """Pasa una conversacion guardada bajo un ID interno (@lid) al telefono real, sin perder mensajes."""
    try:
        db = get_db()
        c = db.cursor()
        c.execute("SELECT id, nombre_cliente FROM conversaciones WHERE session_id = %s", (lid_id,))
        conv_lid = c.fetchone()
        if conv_lid:
            c.execute("SELECT id, nombre_cliente FROM conversaciones WHERE session_id = %s", (telefono,))
            conv_tel = c.fetchone()
            if not conv_tel:
                c.execute("UPDATE conversaciones SET session_id = %s WHERE id = %s", (telefono, conv_lid[0]))
            else:
                # Ya existe la del telefono: se mueven los mensajes y se conserva el nombre cargado a mano
                c.execute("UPDATE mensajes SET conversacion_id = %s WHERE conversacion_id = %s", (conv_tel[0], conv_lid[0]))
                if conv_lid[1] and not conv_tel[1]:
                    c.execute("UPDATE conversaciones SET nombre_cliente = %s WHERE id = %s", (conv_lid[1], conv_tel[0]))
                try:
                    c.execute("DELETE FROM conversaciones WHERE id = %s", (conv_lid[0],))
                except Exception:
                    # si hay tablas que la referencian, queda marcada en vez de borrarse
                    c.execute("UPDATE conversaciones SET session_id = %s WHERE id = %s", (f"{lid_id}_unido", conv_lid[0]))
        c.execute("UPDATE mensajes_log SET session_id = %s WHERE session_id = %s", (telefono, lid_id))
        db.commit(); c.close(); db.close()
    except Exception as e:
        print(f"❌ Error unificando {lid_id} -> {telefono}: {e}")

def guardar_nombre_cliente(numero, push_name):
    """Completa conversaciones.nombre_cliente con el nombre de perfil de WhatsApp si esta vacio."""
    nombre = (push_name or "").strip()
    if not nombre or nombre == numero:
        return
    try:
        db = get_db()
        c = db.cursor()
        c.execute(
            "UPDATE conversaciones SET nombre_cliente = %s WHERE session_id = %s AND (nombre_cliente IS NULL OR nombre_cliente = '')",
            (nombre[:120], numero),
        )
        db.commit(); c.close(); db.close()
    except Exception as e:
        print(f"❌ Error guardando nombre: {e}")

async def enviar_respuesta_whatsapp(numero: str, texto: str):
    # OJO: WHATSAPP_SOLO_ESCUCHA se controla en el webhook (respuestas automaticas);
    # los mensajes del operador desde el panel siempre se envian.
    if BRIDGE_API_KEY:
        try:
            async with httpx.AsyncClient() as http_client:
                res = await http_client.post(
                    f"{BRIDGE_URL}/api/instancias/{BRIDGE_INSTANCE}/send-text",
                    headers=_bridge_headers(),
                    json={"number": numero, "text": texto},
                    timeout=15.0
                )
                if res.status_code >= 300:
                    print(f"❌ Bridge send-text {res.status_code} a {numero}: {res.text[:300]}")
        except Exception as e:
            print(f"❌ Error enviando por bridge: {e}")
        return
    async with httpx.AsyncClient() as http_client:
        try:
            await http_client.post(
                f"{EVOLUTION_API_URL}/message/sendText/{INSTANCE_NAME}",
                headers={"apikey": EVOLUTION_API_KEY, "Content-Type": "application/json"},
                json={"number": numero, "text": texto},
                timeout=10.0
            )
        except Exception as e:
            print(f"❌ Error enviando respuesta a WhatsApp: {e}")

async def enviar_respuesta_telegram(chat_id: str, texto: str):
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
        payload = {"chat_id": chat_id, "text": texto}
        async with httpx.AsyncClient() as http_client:
            await http_client.post(url, json=payload, timeout=10.0)
    except Exception as e:
        print(f"❌ Error enviando respuesta a Telegram: {e}")

async def procesar_mensaje_core(
    session_id: str,
    mensaje_cliente: str,
    archivos_bytes: Optional[List[dict]] = None,
    origen_rol: str = "user",
    canal_slug: str = "whatsapp"
):
    try:
        db = get_db()
        cursor = db.cursor(dictionary=True)

        cursor.execute("SELECT modo FROM canales WHERE slug = %s", (canal_slug,))
        canal = cursor.fetchone()
        modo_global = canal["modo"] if canal else "ia_hibrida"

        # SOLO WhatsApp nace mudo (humano). Web, Telegram y el resto nacen con IA activa.
        if canal_slug == "whatsapp":
            estado_bot_inicial = "humano"
        else:
            estado_bot_inicial = "activo"

        cursor.execute("SELECT id, estado_bot FROM conversaciones WHERE session_id = %s", (session_id,))
        conv = cursor.fetchone()
        if not conv:
            cursor.execute(
                "INSERT INTO conversaciones (session_id, ultimo_mensaje, empresa_id, estado_atencion, estado_bot) VALUES (%s, %s, 'euroaberturas', 'nuevo', %s)",
                (session_id, mensaje_cliente[:100] if mensaje_cliente else "Archivo adjunto", estado_bot_inicial)
            )
            db.commit()
            conv_id = cursor.lastrowid
            estado_bot = estado_bot_inicial
        else:
            conv_id = conv["id"]
            estado_bot = conv["estado_bot"]

        cursor.execute(
            "INSERT INTO mensajes (conversacion_id, rol, texto) VALUES (%s, %s, %s)",
            (conv_id, origen_rol, mensaje_cliente or "Archivo adjunto")
        )
        cursor.execute(
            "UPDATE conversaciones SET ultimo_mensaje = %s WHERE id = %s",
            (mensaje_cliente[:100] if mensaje_cliente else "Archivo adjunto", conv_id)
        )
        db.commit()

        if origen_rol == 'human_operator' or estado_bot == 'humano':
            cursor.close()
            db.close()
            return None, 0

        if modo_global in ['solo_humano', 'desactivado'] and (estado_bot != 'activo' or canal_slug == 'whatsapp'):
            cursor.close()
            db.close()
            return None, 0

        # Ultimos 20 mensajes ANTERIORES al actual (antes tomaba los 20 primeros de la charla
        # y repetia el mensaje actual dos veces)
        cursor.execute(
            "SELECT rol, texto FROM mensajes WHERE conversacion_id = %s ORDER BY id DESC LIMIT 21",
            (conv_id,)
        )
        filas_historial = list(reversed(cursor.fetchall()))[:-1]

        contenidos = []
        for fila in filas_historial:
            texto_hist = (fila["texto"] or "").strip()
            if not texto_hist:
                continue
            rol_gemini = "user" if fila["rol"] in ["user", "human_operator"] else "model"
            if not contenidos and rol_gemini == "model":
                continue  # Gemini espera que la charla empiece con el cliente
            contenidos.append(
                types.Content(
                    role=rol_gemini,
                    parts=[types.Part.from_text(text=texto_hist)]
                )
            )

        partes_actuales = []
        if mensaje_cliente:
            partes_actuales.append(types.Part.from_text(text=mensaje_cliente))

        if archivos_bytes:
            for arch in archivos_bytes:
                partes_actuales.append(
                    types.Part.from_bytes(data=arch["data"], mime_type=arch["mime"])
                )

        contenidos.append(types.Content(role="user", parts=partes_actuales))

        system_prompt = cargar_prompt_sistema()
        max_reintentos = 3
        respuesta_bot = None

        for intento in range(max_reintentos):
            try:
                response = await asyncio.to_thread(
                    client.models.generate_content,
                    model=GEMINI_MODEL,
                    contents=contenidos,
                    config=types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        temperature=0.3
                    ),
                )
                respuesta_bot = (response.text or "").strip() or None
                if respuesta_bot:
                    break
                motivo = getattr(response, "prompt_feedback", None) or getattr(
                    (response.candidates or [None])[0], "finish_reason", None)
                raise RuntimeError(f"Gemini devolvio respuesta vacia ({motivo})")
            except Exception as e_api:
                ULTIMO_ERROR_IA["fecha"] = datetime.now().isoformat(sep=" ", timespec="seconds")
                ULTIMO_ERROR_IA["detalle"] = f"{type(e_api).__name__}: {e_api}"[:500]
                print(f"❌ Gemini ({GEMINI_MODEL}) intento {intento + 1}/{max_reintentos} [{session_id}]: {e_api}")
                respuesta_bot = None
                if intento < max_reintentos - 1:
                    await asyncio.sleep(2)

        if respuesta_bot:
            cursor.execute(
                "INSERT INTO mensajes (conversacion_id, rol, texto) VALUES (%s, 'model', %s)",
                (conv_id, respuesta_bot)
            )
            cursor.execute(
                "UPDATE conversaciones SET ultimo_mensaje = %s WHERE id = %s",
                (respuesta_bot[:100], conv_id)
            )
            db.commit()
            mensaje_id = cursor.lastrowid
        else:
            mensaje_id = 0

        cursor.close()
        db.close()
        return respuesta_bot, mensaje_id

    except Exception as e:
        print(f"❌ Error en procesar_mensaje_core: {str(e)}")
        return None, 0

# --- ESTADO DE WHATSAPP Y ALERTA POR TELEGRAM ---
# Si WhatsApp se desvincula (state "close") el bot deja de recibir mensajes sin que nadie se entere.
# Con TELEGRAM_ALERTA_CHAT_ID en .env, el bot avisa por Telegram cuando pasa eso y cuando vuelve.
TELEGRAM_ALERTA_TOKEN = os.getenv("TELEGRAM_ALERTA_TOKEN", "") or os.getenv("TELEGRAM_TOKEN", "")
TELEGRAM_ALERTA_CHAT_ID = os.getenv("TELEGRAM_ALERTA_CHAT_ID", "")
ALERTA_CADA_MIN = int(os.getenv("ALERTA_CADA_MIN", "5"))
ALERTA_HORAS_SIN_MENSAJES = int(os.getenv("ALERTA_HORAS_SIN_MENSAJES", "12"))
ALERTA_REPETIR_HORAS = 6

def _buscar_state(d):
    """Saca el 'state' (open, close, connecting) de la respuesta del bridge/Evolution."""
    if isinstance(d, dict):
        if isinstance(d.get("state"), str):
            return d["state"]
        for v in d.values():
            r = _buscar_state(v)
            if r:
                return r
    return None

async def estado_whatsapp():
    wa = {"conexion": None, "state": None, "ultimo_aviso_webhook": ULTIMO_WEBHOOK,
          "ultimo_entrante": None, "horas_sin_entrantes": None}
    if not BRIDGE_API_KEY or BRIDGE_API_KEY.strip() in ("-", "x", "xxx"):
        wa["conexion"] = "BRIDGE_API_KEY vacia o de relleno en .env: el bot no puede hablar con el bridge"
    else:
        try:
            cod, est = await asyncio.wait_for(_bridge("GET", f"/api/instancias/{BRIDGE_INSTANCE}/estado"), 8)
            wa["conexion"] = est if cod == 200 else f"bridge respondio {cod}: {str(est)[:200]}"
            wa["state"] = _buscar_state(est) if cod == 200 else None
        except Exception as e:
            wa["conexion"] = f"error: {type(e).__name__}: {e}"[:300]
    try:
        db = get_db(); c = db.cursor()
        c.execute("""SELECT MAX(fecha), TIMESTAMPDIFF(HOUR, MAX(fecha), NOW()) FROM mensajes_log
                     WHERE canal='whatsapp' AND direccion='entrante' AND es_grupo=0""")
        f = c.fetchone()
        if f and f[0]:
            wa["ultimo_entrante"] = str(f[0]); wa["horas_sin_entrantes"] = f[1]
        c.close(); db.close()
    except Exception as e:
        wa["ultimo_entrante"] = f"error: {e}"
    return wa

async def enviar_alerta_telegram(texto: str):
    if not (TELEGRAM_ALERTA_TOKEN and TELEGRAM_ALERTA_CHAT_ID):
        print(f"⚠️ Alerta (sin Telegram configurado): {texto}")
        return
    try:
        async with httpx.AsyncClient() as http_client:
            await http_client.post(
                f"https://api.telegram.org/bot{TELEGRAM_ALERTA_TOKEN}/sendMessage",
                json={"chat_id": TELEGRAM_ALERTA_CHAT_ID, "text": texto}, timeout=15.0)
    except Exception as e:
        print(f"❌ No se pudo mandar la alerta por Telegram: {e}")

_ALERTA = {"caido_desde": None, "ultimo_aviso_caido": None, "ultimo_aviso_silencio": None}

async def vigilar_whatsapp():
    await asyncio.sleep(60)  # dejar arrancar al bridge
    while True:
        try:
            wa = await estado_whatsapp()
            ahora = datetime.now()
            conectado = wa["state"] == "open"
            if not conectado:
                if _ALERTA["caido_desde"] is None:
                    _ALERTA["caido_desde"] = ahora
                ultimo = _ALERTA["ultimo_aviso_caido"]
                if ultimo is None or ahora - ultimo >= timedelta(hours=ALERTA_REPETIR_HORAS):
                    detalle = wa["state"] or str(wa["conexion"])[:150]
                    await enviar_alerta_telegram(
                        f"⚠️ El WhatsApp de ventas de Euro Aberturas está desconectado ({detalle}). "
                        f"No entran mensajes al bot. Volvé a vincularlo con el QR (qr.html).")
                    _ALERTA["ultimo_aviso_caido"] = ahora
            else:
                if _ALERTA["ultimo_aviso_caido"] is not None:
                    await enviar_alerta_telegram("✅ El WhatsApp de ventas de Euro Aberturas volvió a conectarse.")
                    _ALERTA["ultimo_aviso_silencio"] = ahora  # no avisar del silencio recien reconectado
                _ALERTA["caido_desde"] = None
                _ALERTA["ultimo_aviso_caido"] = None
                horas = wa["horas_sin_entrantes"]
                ult = _ALERTA["ultimo_aviso_silencio"]
                if (isinstance(horas, int) and horas >= ALERTA_HORAS_SIN_MENSAJES
                        and (ult is None or ahora - ult >= timedelta(hours=ALERTA_HORAS_SIN_MENSAJES))):
                    await enviar_alerta_telegram(
                        f"⚠️ WhatsApp de Euro figura conectado pero no entra ningún mensaje de clientes hace {horas} h "
                        f"(último: {wa['ultimo_entrante']}). Si no es fin de semana, revisá el webhook.")
                    _ALERTA["ultimo_aviso_silencio"] = ahora
        except Exception as e:
            print(f"❌ vigilar_whatsapp: {e}")
        await asyncio.sleep(max(ALERTA_CADA_MIN, 1) * 60)

@app.on_event("startup")
async def iniciar_vigilancia():
    if ALERTA_CADA_MIN > 0:
        asyncio.create_task(vigilar_whatsapp())

# --- SALUD (para ver por que no contesta la IA) ---
@app.get("/api/salud")
@app.get("/bot_euroaberturas/api/salud")
async def salud(probar_ia: int = 0):
    estado = {"modelo": GEMINI_MODEL, "base": None, "ia": None, "ultimo_error_ia": ULTIMO_ERROR_IA,
              "prompt_cargado": len(cargar_prompt_sistema())}
    try:
        db = get_db(); c = db.cursor()
        c.execute("SELECT COUNT(*) FROM conversaciones")
        estado["base"] = f"ok ({c.fetchone()[0]} conversaciones)"
        c.close(); db.close()
    except Exception as e:
        estado["base"] = f"error: {e}"
    estado["whatsapp"] = await estado_whatsapp()
    if probar_ia:
        try:
            r = await asyncio.to_thread(client.models.generate_content, model=GEMINI_MODEL, contents="Respondé solo: ok")
            estado["ia"] = f"ok: {(r.text or '').strip()[:40]}"
        except Exception as e:
            estado["ia"] = f"error: {type(e).__name__}: {e}"[:500]
    return estado

# --- VISTAS HTML ---
@app.get("/")
@app.get("/index.html")
async def ver_index():
    if os.path.exists("index.html"):
        return FileResponse("index.html")
    return HTMLResponse("<h2>Bot Euroaberturas Activo 🪟</h2>")

@app.get("/admin")
@app.get("/admin.html")
async def ver_admin():
    if os.path.exists("admin.html"):
        return FileResponse("admin.html")
    return HTMLResponse("<h2>Archivo admin.html no encontrado</h2>")

@app.get("/dashboard")
@app.get("/dashboard.html")
async def ver_dashboard():
    if os.path.exists("dashboard.html"):
        return FileResponse("dashboard.html")
    return HTMLResponse("<h2>Archivo dashboard.html no encontrado</h2>")

# --- DASHBOARD DE ANALISIS (sobre mensajes_log) ---
import unicodedata
import statistics
from datetime import datetime, timedelta

def _normalizar(t):
    return unicodedata.normalize("NFD", (t or "").lower()).encode("ascii", "ignore").decode()

_PALABRAS_CIERRE = {
    "gracias", "gracia", "muchas", "mil", "ok", "oka", "okey", "okay", "dale", "daleee", "chau", "chao", "perfecto",
    "listo", "genial", "buenisimo", "excelente", "bueno", "buenas", "bien", "si", "sii", "saludos", "abrazo",
    "hasta", "luego", "despues", "entendido", "claro", "joya", "barbaro", "de", "nada", "igualmente", "ahh", "ah",
    "ahi", "estamos", "en", "contacto", "gracais", "grax", "gracs", "vale", "fenomeno", "buen", "dia", "tarde", "noche",
}

def es_cierre(texto):
    """True si el mensaje es solo una despedida/agradecimiento y no espera respuesta."""
    import re
    t = _normalizar(texto)
    if t.startswith("[") or "[[media" in t:
        return False  # imagenes, audios, documentos: si esperan atencion
    palabras = re.findall(r"[a-z0-9]+", t)
    if not palabras:
        return True  # solo emojis o signos (👍, ...)
    return len(palabras) <= 6 and all(p in _PALABRAS_CIERRE for p in palabras)

_SALUDOS_AUTO = [_normalizar(x).strip() for x in os.getenv(
    "SALUDOS_AUTOMATICOS", "gracias por comunicarte|nuestro horario de atencion").split("|") if x.strip()]
DIAS_SEGUIMIENTO = int(os.getenv("DIAS_SEGUIMIENTO", "7"))

def es_saludo_auto(texto):
    """True si el mensaje saliente es el saludo automatico de WhatsApp Business (no cuenta como respuesta)."""
    t = _normalizar(texto)
    return any(x in t for x in _SALUDOS_AUTO)

def _fuera_de_horario(f):
    return f.weekday() >= 5 or not (8 <= f.hour < 17)

def cargar_categorias():
    ruta = os.path.join(os.path.dirname(os.path.abspath(__file__)), "categorias.json")
    try:
        with open(ruta, "r", encoding="utf-8") as f:
            datos = json.load(f)
        return {nombre: [_normalizar(p) for p in palabras] for nombre, palabras in datos.items()}
    except Exception as e:
        print(f"❌ No se pudo leer categorias.json: {e}")
        return {}

def _stats_tiempos(minutos):
    if not minutos:
        return {"respuestas": 0, "mediana_min": None, "promedio_min": None, "p90_min": None, "pct_15min": None, "pct_1h": None, "pct_24h": None}
    n = len(minutos)
    ordenados = sorted(minutos)
    return {
        "respuestas": n,
        "mediana_min": round(statistics.median(minutos), 1),
        # p90: 9 de cada 10 respuestas llegaron antes de este tiempo (el promedio lo infla un solo chat olvidado)
        "p90_min": round(ordenados[min(n - 1, int(0.9 * n))], 1),
        "promedio_min": round(sum(minutos) / n, 1),
        "pct_15min": round(100 * sum(1 for m in minutos if m <= 15) / n, 1),
        "pct_1h": round(100 * sum(1 for m in minutos if m <= 60) / n, 1),
        "pct_24h": round(100 * sum(1 for m in minutos if m <= 1440) / n, 1),
    }

@app.get("/api/admin/dashboard")
async def dashboard_datos(dias: int = 30):
    try:
        dias = max(1, min(int(dias), 3650))
        ahora = datetime.now()
        desde = ahora - timedelta(days=dias)
        categorias = cargar_categorias()

        db = get_db()
        cur = db.cursor(dictionary=True)
        cur.execute(
            "SELECT session_id, fecha, direccion, texto, push_name FROM mensajes_log "
            "WHERE canal='whatsapp' AND es_grupo=0 AND fecha >= %s ORDER BY session_id, fecha, id",
            (desde,),
        )
        filas = cur.fetchall()
        cur.close()
        db.close()

        sesiones = {}
        for f in filas:
            sesiones.setdefault(f["session_id"], []).append(f)

        tiempos_global = []
        por_dia = {}
        cats = {n: {"conversaciones": 0, "sin_contestar": 0, "tiempos": []} for n in categorias}
        cats["Sin categoría"] = {"conversaciones": 0, "sin_contestar": 0, "tiempos": []}
        sin_contestar = []
        lista = []                   # una fila por conversacion, para hacer clic desde el tablero
        saludos_auto = 0
        entrantes = salientes = 0
        por_hora = [0] * 24          # mensajes del cliente por hora del dia
        por_semana = [0] * 7         # lunes=0 ... domingo=6
        fuera_horario = 0            # mensajes del cliente fuera de lun-vie 8 a 17
        primeras = []                # minutos hasta la primera respuesta de cada conversacion

        for sid, msgs in sesiones.items():
            pendiente = None  # fecha del primer mensaje del cliente sin contestar
            ultimo_cliente = ""
            nombre = None
            texto_cliente = []
            tiempos_sesion = []
            inicio = None
            for m in msgs:
                dia = m["fecha"].strftime("%Y-%m-%d")
                d = por_dia.setdefault(dia, {"entrantes": 0, "salientes": 0})
                if m["direccion"] == "entrante":
                    entrantes += 1
                    d["entrantes"] += 1
                    por_hora[m["fecha"].hour] += 1
                    por_semana[m["fecha"].weekday()] += 1
                    if _fuera_de_horario(m["fecha"]):
                        fuera_horario += 1
                    if inicio is None:
                        inicio = m["fecha"]
                    if pendiente is None and not es_cierre(m["texto"]):
                        pendiente = m["fecha"]
                    ultimo_cliente = m["texto"] or ""
                    texto_cliente.append(_normalizar(m["texto"]))
                    if m["push_name"]:
                        nombre = m["push_name"]
                else:
                    salientes += 1
                    d["salientes"] += 1
                    if es_saludo_auto(m["texto"]):
                        saludos_auto += 1
                        continue  # el saludo automatico no es una respuesta
                    if pendiente is not None:
                        minutos = (m["fecha"] - pendiente).total_seconds() / 60
                        tiempos_sesion.append(minutos)
                        pendiente = None

            if not texto_cliente:
                continue  # conversacion sin mensajes del cliente en el periodo
            if tiempos_sesion:
                primeras.append(tiempos_sesion[0])
            junto = " ".join(texto_cliente)
            asignadas = [n for n, palabras in categorias.items() if any(p in junto for p in palabras)] or ["Sin categoría"]
            for n in asignadas:
                cats[n]["conversaciones"] += 1
                cats[n]["tiempos"].extend(tiempos_sesion)
                if pendiente is not None:
                    cats[n]["sin_contestar"] += 1
            tiempos_global.extend(tiempos_sesion)
            ultimo = msgs[-1]
            ultimo_de_euro = ultimo["direccion"] != "entrante"
            if pendiente is not None:
                estado = "sin_contestar"
            elif ultimo_de_euro and "Presupuestos" in asignadas and (ahora - ultimo["fecha"]).days >= DIAS_SEGUIMIENTO:
                estado = "sin_seguimiento"
            else:
                estado = "ok"
            lista.append({
                "session_id": sid,
                "nombre": nombre,
                "inicio": inicio.isoformat(sep=" ", timespec="minutes") if inicio else None,
                "ultimo": ultimo["fecha"].isoformat(sep=" ", timespec="minutes"),
                "ultimo_de": "euro" if ultimo_de_euro else "cliente",
                "estado": estado,
                "categorias": asignadas,
                "primera_respuesta_min": round(tiempos_sesion[0], 1) if tiempos_sesion else None,
                "fuera_horario": bool(inicio and _fuera_de_horario(inicio)),
                "hora_inicio": inicio.hour if inicio else None,
                "dia_inicio": inicio.weekday() if inicio else None,
                "ultimo_mensaje": (ultimo_cliente or "")[:120],
            })
            if pendiente is not None:
                sin_contestar.append({
                    "session_id": sid,
                    "nombre": nombre,
                    "desde": pendiente.isoformat(sep=" "),
                    "espera_horas": round((ahora - pendiente).total_seconds() / 3600, 1),
                    "ultimo_mensaje": ultimo_cliente[:120],
                    "categorias": asignadas,
                })

        sin_contestar.sort(key=lambda x: x["espera_horas"], reverse=True)
        conversaciones = sum(1 for msgs in sesiones.values() if any(m["direccion"] == "entrante" for m in msgs))

        return {
            "status": "ok",
            "dias": dias,
            "totales": {
                "conversaciones": conversaciones,
                "mensajes_entrantes": entrantes,
                "mensajes_salientes": salientes,
                "sin_contestar": len(sin_contestar),
                "sin_seguimiento": sum(1 for x in lista if x["estado"] == "sin_seguimiento"),
                "saludos_automaticos": saludos_auto,
                "conversaciones_fuera_horario": sum(1 for x in lista if x["fuera_horario"]),
            },
            "dias_seguimiento": DIAS_SEGUIMIENTO,
            "tiempos": _stats_tiempos(tiempos_global),
            "primera_respuesta": _stats_tiempos(primeras),
            "por_hora": por_hora,
            "por_semana": por_semana,
            "fuera_horario": fuera_horario,
            "categorias": [
                {"nombre": n, "conversaciones": v["conversaciones"], "sin_contestar": v["sin_contestar"], **_stats_tiempos(v["tiempos"])}
                for n, v in cats.items()
            ],
            "por_dia": [{"dia": k, **v} for k, v in sorted(por_dia.items())],
            "sin_contestar": sin_contestar[:100],
            "conversaciones": sorted(lista, key=lambda x: x["ultimo"], reverse=True)[:3000],
        }
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.get("/canales")
@app.get("/canales.html")
async def vista_canales():
    if os.path.exists("canales.html"):
        return FileResponse("canales.html")
    return HTMLResponse("<h2>Archivo canales.html no encontrado</h2>")

# --- RECEPTOR WEB UNIFICADO (SOPORTA NGINX / CUALQUIER RUTA POST) ---
@app.post("/")
@app.post("/index.html")
@app.post("/api/motor-ia")       # <--- LA LLAVE MAESTRA PARA NGINX
@app.post("/api/motor-ia/")
@app.post("/bot_euroaberturas/api/motor-ia")
@app.post("/bot_euroaberturas/api/motor-ia/")
@app.post("/motor-ia")
@app.post("/motor-ia/")
@app.post("/bot_euroaberturas")
@app.post("/bot_euroaberturas/")
@app.post("/bot_euroaberturas/motor-ia")
@app.post("/bot_euroaberturas/motor-ia/")
@app.post("/chat")
@app.post("/api/chat")
async def receptor_web_unificado(
    request: Request,
    session_id: Optional[str] = Form(None),
    mensaje_cliente: Optional[str] = Form(None),
    archivos: Optional[List[UploadFile]] = File(None)
):
    archivos_bytes = []
    
    if not session_id or mensaje_cliente is None:
        try:
            form = await request.form()
            session_id = session_id or form.get("session_id") or form.get("sessionId")
            mensaje_cliente = mensaje_cliente or form.get("mensaje_cliente") or form.get("mensaje") or form.get("texto")
        except Exception:
            pass

    if not session_id or mensaje_cliente is None:
        try:
            json_data = await request.json()
            session_id = session_id or json_data.get("session_id") or json_data.get("sessionId")
            mensaje_cliente = mensaje_cliente or json_data.get("mensaje_cliente") or json_data.get("mensaje") or json_data.get("texto")
        except Exception:
            pass

    session_id = session_id or "sesion_web"
    mensaje_cliente = mensaje_cliente or "Consulta desde web"

    if archivos:
        for file in archivos:
            content = await file.read()
            archivos_bytes.append({"data": content, "mime": getattr(file, "content_type", "image/jpeg")})

    respuesta, mensaje_id = await procesar_mensaje_core(
        session_id=session_id,
        mensaje_cliente=mensaje_cliente,
        archivos_bytes=archivos_bytes,
        origen_rol="user",
        canal_slug="web"
    )

    resp_text = respuesta or RESPALDO_WEB

    return {
        "status": "ok" if respuesta else "sin_ia",
        "respuesta": resp_text,
        "response": resp_text,
        "texto": resp_text,
        "mensaje_id": mensaje_id
    }

# --- FEEDBACK UNIFICADO ---
@app.post("/api/motor-ia/feedback") # <--- LA LLAVE MAESTRA PARA NGINX
@app.post("/bot_euroaberturas/api/motor-ia/feedback")
@app.post("/feedback")
@app.post("/feedback/")
@app.post("/motor-ia/feedback")
@app.post("/motor-ia/feedback/")
@app.post("/bot_euroaberturas/feedback")
@app.post("/bot_euroaberturas/motor-ia/feedback")
async def recibir_feedback(mensaje_id: int = Form(0), rating: int = Form(0)):
    try:
        if mensaje_id > 0:
            db = get_db()
            cursor = db.cursor()
            cursor.execute("UPDATE mensajes SET rating = %s WHERE id = %s", (rating, mensaje_id))
            db.commit()
            cursor.close()
            db.close()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

# --- WEBHOOK WHATSAPP ---
@app.post("/webhook/whatsapp")
@app.post("/webhook/")
async def webhook_whatsapp(request: Request, background_tasks: BackgroundTasks):
    try:
        data = await request.json()
        event = data.get("event")
        ULTIMO_WEBHOOK["fecha"] = datetime.now().isoformat(sep=" ", timespec="seconds")
        ULTIMO_WEBHOOK["evento"] = event

        if event in ["messages.upsert", "MESSAGES_UPSERT"]:
            msg_data = data.get("data", {})
            key = msg_data.get("key", {})

            remote_jid = key.get("remoteJid", "")
            es_grupo = "@g.us" in remote_jid
            numero = remote_jid.split("@")[0]
            # Si el chat viene como ID interno (@lid), usar el telefono real cuando WhatsApp lo informa
            alt_jid = key.get("remoteJidAlt") or ""
            if remote_jid.endswith("@lid") and alt_jid.endswith("@s.whatsapp.net"):
                numero = alt_jid.split("@")[0]
                await asyncio.to_thread(unificar_lid, remote_jid.split("@")[0], numero)
            is_from_me = key.get("fromMe", False)
            rol_asignado = "human_operator" if is_from_me else "user"

            message_content = msg_data.get("message", {}) or {}
            tipo = msg_data.get("messageType") or (next(iter(message_content), "desconocido"))
            mensaje = ""
            if "conversation" in message_content:
                mensaje = message_content["conversation"]
            elif "extendedTextMessage" in message_content:
                mensaje = message_content["extendedTextMessage"].get("text", "")
            else:
                for k in ("imageMessage", "videoMessage", "documentMessage"):
                    if k in message_content:
                        mensaje = message_content[k].get("caption", "") or ""
                        break

            media = await asyncio.to_thread(extraer_media, msg_data, message_content)
            # No guardar el base64 gigante dentro del raw
            try:
                for contenedor in (message_content, msg_data):
                    contenedor.pop("base64", None)
                for k in MEDIA_TIPOS:
                    if k in message_content:
                        message_content[k].pop("base64", None)
            except Exception:
                pass

            # Registro completo (incluye grupos, multimedia y mensajes propios)
            log_mensaje(
                "whatsapp", data.get("instance") or BRIDGE_INSTANCE, numero,
                "saliente_operador" if is_from_me else "entrante", tipo, mensaje,
                es_grupo=1 if es_grupo else 0, push_name=msg_data.get("pushName"),
                wa_id=key.get("id"), raw=data,
                archivo=media[0] if media else None, mime=media[1] if media else None
            )
            if media and MEDIA_ANALISIS and key.get("id"):
                background_tasks.add_task(asyncio.to_thread, analizar_media_sync, key.get("id"), media[1], media[2])

            if es_grupo:
                return {"status": "ignored_group"}

            # Si hay multimedia, el panel recibe un marcador [[media:archivo|mime]]
            archivos_ia = None
            if media:
                nombre_arch, mime_arch, datos_arch = media
                etiqueta = ("📷 Imagen" if mime_arch.startswith("image/") else
                            "🎤 Audio" if mime_arch.startswith("audio/") else
                            "🎬 Video" if mime_arch.startswith("video/") else "📄 Documento")
                mensaje = f"{etiqueta} [[media:{nombre_arch}|{mime_arch}]]" + (chr(10) + mensaje if mensaje else "")
                if not is_from_me and (mime_arch.startswith(("image/", "audio/")) or mime_arch == "application/pdf"):
                    archivos_ia = [{"data": datos_arch, "mime": mime_arch}]

            if mensaje:
                respuesta, _ = await procesar_mensaje_core(
                    session_id=numero,
                    mensaje_cliente=mensaje,
                    archivos_bytes=archivos_ia,
                    origen_rol=rol_asignado,
                    canal_slug="whatsapp"
                )

                if not is_from_me:
                    guardar_nombre_cliente(numero, msg_data.get("pushName"))

                if respuesta and not is_from_me and not WHATSAPP_SOLO_ESCUCHA:
                    log_mensaje("whatsapp", BRIDGE_INSTANCE, numero, "saliente_bot", "conversation", respuesta)
                    background_tasks.add_task(enviar_respuesta_whatsapp, numero, respuesta)

        return {"status": "success"}
    except Exception as e:
        ULTIMO_WEBHOOK["error"] = f"{datetime.now().isoformat(sep=' ', timespec='seconds')} {type(e).__name__}: {e}"[:500]
        print(f"❌ Webhook WhatsApp: {type(e).__name__}: {e}")
        return {"status": "error", "detalle": str(e)}

# --- CONEXION WHATSAPP VIA BRIDGE ---
async def _bridge(metodo: str, ruta: str, body=None):
    if not BRIDGE_API_KEY:
        return 0, {"error": "Falta BRIDGE_API_KEY en .env"}
    async with httpx.AsyncClient() as http_client:
        res = await http_client.request(
            metodo, f"{BRIDGE_URL}{ruta}", headers=_bridge_headers(), json=body, timeout=20.0
        )
        try:
            return res.status_code, res.json()
        except Exception:
            return res.status_code, {"raw": res.text}

@app.get("/api/media/{nombre}")
@app.get("/bot_euroaberturas/api/media/{nombre}")
async def ver_media(nombre: str):
    if not re.fullmatch(r"[0-9a-f]{32}\.[A-Za-z0-9]{1,8}", nombre):
        return {"error": "nombre invalido"}
    ruta = os.path.join(MEDIA_DIR, nombre)
    if not os.path.isfile(ruta):
        return {"error": "no existe"}
    return FileResponse(ruta)

@app.post("/api/conexion-crear")
@app.post("/bot_euroaberturas/api/conexion-crear")
async def conexion_crear():
    """Crea la instancia (si no existe) y configura el webhook hacia este bot."""
    try:
        cod, crear = await _bridge("POST", "/api/instancias", {"nombre": BRIDGE_INSTANCE})
        if cod not in (200, 201, 409):
            return {"status": "error", "paso": "crear", "detalle": crear}
        webhook = None
        if BRIDGE_WEBHOOK_URL:
            _, webhook = await _bridge(
                "POST", f"/api/instancias/{BRIDGE_INSTANCE}/webhook",
                {"url": BRIDGE_WEBHOOK_URL, "events": ["MESSAGES_UPSERT"], "base64": True}
            )
        return {"status": "ok", "instancia": BRIDGE_INSTANCE, "crear": crear, "webhook": webhook}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.get("/api/conexion-qr")
@app.get("/bot_euroaberturas/api/conexion-qr")
async def conexion_qr():
    try:
        _, data = await _bridge("GET", f"/api/instancias/{BRIDGE_INSTANCE}/qr")
        return data
    except Exception as e:
        return {"error": str(e)}

@app.get("/api/conexion-estado")
@app.get("/bot_euroaberturas/api/conexion-estado")
async def conexion_estado():
    try:
        _, data = await _bridge("GET", f"/api/instancias/{BRIDGE_INSTANCE}/estado")
        return data
    except Exception as e:
        return {"error": str(e)}

# --- ENDPOINTS API ERP / ADMIN ---
@app.get("/api/chats")
async def listar_chats():
    try:
        db = get_db()
        cursor = db.cursor(dictionary=True)
        cursor.execute("""
            SELECT c.*, (SELECT MAX(m.`timestamp`) FROM mensajes m WHERE m.conversacion_id = c.id) AS ultima_actividad
            FROM conversaciones c
            ORDER BY ultima_actividad DESC, c.id DESC
        """)
        chats = cursor.fetchall()
        cursor.close()
        db.close()
        return {"status": "ok", "chats": chats}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.get("/api/chat/{session_id}")
async def obtener_historial_chat(session_id: str):
    try:
        db = get_db()
        cursor = db.cursor(dictionary=True)
        cursor.execute("""
            SELECT m.* FROM mensajes m
            JOIN conversaciones c ON m.conversacion_id = c.id
            WHERE c.session_id = %s
            ORDER BY m.id ASC
        """, (session_id,))
        mensajes = cursor.fetchall()
        cursor.close()
        db.close()
        return {"status": "ok", "mensajes": mensajes}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.post("/api/actualizar-chat")
async def actualizar_chat(
    session_id: str = Form(...),
    nombre_cliente: Optional[str] = Form(None),
    etiquetas: Optional[str] = Form(None),
    estado_atencion: Optional[str] = Form("nuevo")
):
    try:
        db = get_db()
        cursor = db.cursor()
        cursor.execute("""
            UPDATE conversaciones 
            SET nombre_cliente = %s, etiquetas = %s, estado_atencion = %s 
            WHERE session_id = %s
        """, (nombre_cliente, etiquetas, estado_atencion, session_id))
        db.commit()
        cursor.close()
        db.close()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.post("/api/cambiar-estado")
async def cambiar_estado_bot(session_id: str = Form(...), estado: str = Form(...)):
    try:
        db = get_db()
        cursor = db.cursor()
        cursor.execute("UPDATE conversaciones SET estado_bot = %s WHERE session_id = %s", (estado, session_id))
        db.commit()
        cursor.close()
        db.close()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.post("/api/enviar-mensaje")
async def enviar_mensaje_operador(session_id: str = Form(...), texto: str = Form(...), background_tasks: BackgroundTasks = None):
    try:
        db = get_db()
        cursor = db.cursor(dictionary=True)
        cursor.execute("SELECT id FROM conversaciones WHERE session_id = %s", (session_id,))
        conv = cursor.fetchone()
        
        if not conv:
            cursor.execute(
                "INSERT INTO conversaciones (session_id, ultimo_mensaje, empresa_id, estado_atencion) VALUES (%s, %s, 'euroaberturas', 'progreso')",
                (session_id, texto[:100])
            )
            db.commit()
            conv_id = cursor.lastrowid
        else:
            conv_id = conv["id"]

        cursor.execute(
            "INSERT INTO mensajes (conversacion_id, rol, texto) VALUES (%s, 'human_operator', %s)",
            (conv_id, texto)
        )
        cursor.execute("UPDATE conversaciones SET ultimo_mensaje = %s WHERE id = %s", (texto[:100], conv_id))
        db.commit()

        cursor.close()
        db.close()

        if background_tasks:
            if session_id.startswith("tg_"):
                chat_id_telegram = session_id.replace("tg_", "")
                background_tasks.add_task(enviar_respuesta_telegram, chat_id_telegram, texto)
            elif not session_id.startswith("sesion_"):
                background_tasks.add_task(enviar_respuesta_whatsapp, session_id, texto)

        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.get("/api/admin/canales")
async def obtener_canales():
    try:
        db = get_db()
        cursor = db.cursor(dictionary=True)
        cursor.execute("SELECT * FROM canales")
        canales = cursor.fetchall()
        
        totales = len(canales)
        activos = sum(1 for c in canales if c["activo"])
        configurados = sum(1 for c in canales if c["modo"] != "desactivado")
        
        cursor.close()
        db.close()
        return {
            "status": "ok",
            "resumen": {"totales": totales, "activos": activos, "configurados": configurados},
            "canales": canales
        }
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.post("/api/admin/canales/cambiar-modo")
async def cambiar_modo_canal(slug: str = Form(...), modo: str = Form(...)):
    try:
        db = get_db()
        cursor = db.cursor()
        cursor.execute("UPDATE canales SET modo = %s WHERE slug = %s", (modo, slug))
        db.commit()
        cursor.close()
        db.close()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.get("/api/admin/evolution-instancias")
async def listar_instancias_evolution():
    async with httpx.AsyncClient() as http_client:
        try:
            res = await http_client.get(
                f"{EVOLUTION_API_URL}/instance/fetchInstances",
                headers={"apikey": EVOLUTION_API_KEY},
                timeout=5.0
            )
            return res.json()
        except Exception as e:
            return {"error": str(e)}

@app.get("/api/admin/respuestas-rapidas")
async def obtener_respuestas_rapidas():
    try:
        db = get_db()
        cursor = db.cursor(dictionary=True)
        cursor.execute("SELECT * FROM respuestas_rapidas WHERE activo = 1 ORDER BY atajo ASC")
        data = cursor.fetchall()
        cursor.close()
        db.close()
        return {"status": "ok", "items": data}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.post("/api/admin/respuestas-rapidas/crear")
async def crear_respuesta_rapida(atajo: str = Form(...), texto: str = Form(...), descripcion: Optional[str] = Form("")):
    try:
        db = get_db()
        cursor = db.cursor()
        cursor.execute(
            "INSERT INTO respuestas_rapidas (atajo, texto, descripcion) VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE texto=%s, descripcion=%s",
            (atajo, texto, descripcion, texto, descripcion)
        )
        db.commit()
        cursor.close()
        db.close()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.get("/api/admin/etiquetas")
async def obtener_etiquetas():
    try:
        db = get_db()
        cursor = db.cursor(dictionary=True)
        cursor.execute("SELECT * FROM etiquetas_catalogo ORDER BY id DESC")
        data = cursor.fetchall()
        cursor.close()
        db.close()
        return {"status": "ok", "items": data}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.post("/api/admin/etiquetas/crear")
async def crear_etiqueta(nombre: str = Form(...), color_hex: str = Form("#ca0b0f"), tipo: str = Form("manual")):
    try:
        db = get_db()
        cursor = db.cursor()
        cursor.execute(
            "INSERT INTO etiquetas_catalogo (nombre, color_hex, tipo) VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE color_hex=%s",
            (nombre, color_hex, tipo, color_hex)
        )
        db.commit()
        cursor.close()
        db.close()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.get("/api/admin/departamentos")
async def obtener_departamentos():
    try:
        db = get_db()
        cursor = db.cursor(dictionary=True)
        cursor.execute("SELECT * FROM departamentos ORDER BY id ASC")
        data = cursor.fetchall()
        cursor.close()
        db.close()
        return {"status": "ok", "items": data}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.post("/api/admin/departamentos/crear")
async def crear_departamento(nombre: str = Form(...), codigo: str = Form(...), agentes_count: int = Form(1)):
    try:
        db = get_db()
        cursor = db.cursor()
        cursor.execute(
            "INSERT INTO departamentos (nombre, codigo, agentes_count) VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE nombre=%s, agentes_count=%s",
            (nombre, codigo, agentes_count, nombre, agentes_count)
        )
        db.commit()
        cursor.close()
        db.close()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.get("/api/admin/flujos")
async def obtener_flujos():
    try:
        db = get_db()
        cursor = db.cursor(dictionary=True)
        cursor.execute("SELECT * FROM flujos_config")
        data = cursor.fetchall()
        cursor.close()
        db.close()
        return {"status": "ok", "items": data}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}

@app.post("/api/admin/flujos/guardar")
async def guardar_flujo(clave: str = Form(...), activo: int = Form(1), config_json: str = Form(...)):
    try:
        db = get_db()
        cursor = db.cursor()
        cursor.execute(
            "INSERT INTO flujos_config (clave, activo, config_json) VALUES (%s, %s, %s) ON DUPLICATE KEY UPDATE activo=%s, config_json=%s",
            (clave, activo, config_json, activo, config_json)
        )
        db.commit()
        cursor.close()
        db.close()
        return {"status": "ok"}
    except Exception as e:
        return {"status": "error", "detalle": str(e)}