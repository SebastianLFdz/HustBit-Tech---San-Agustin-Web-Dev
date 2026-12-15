# app.py
import base64
import hmac
import json
import time
import urllib.error
import urllib.request
import os
import psycopg
from psycopg.rows import dict_row, tuple_row
from flask import (
    Flask,
    Response,
    abort,
    g,
    redirect,
    render_template,
    render_template_string,
    request,
    send_from_directory,
    session,
    url_for,
)
import psycopg
from psycopg import Connection
import resend
from dotenv import load_dotenv
from werkzeug.security import check_password_hash, generate_password_hash

# Cargar variables locales; en Vercel se usan las variables configuradas en el proyecto.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, "test.env"))

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "clave-segura-local")

def _conectar(**opciones):
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        raise ValueError("La variable de entorno DATABASE_URL no está configurada.")
    # La integración de Neon en Vercel mantiene DATABASE_URL al día cuando se rota
    # la contraseña, pero apunta a otra base del mismo proyecto de Neon;
    # DATABASE_NAME elige la base de este sitio.
    nombre = os.environ.get("DATABASE_NAME")
    if nombre:
        opciones["dbname"] = nombre
    return psycopg.connect(db_url, **opciones)


# Función para conectarnos a Neon
def get_db_connection():
    return _conectar(row_factory=dict_row)


# ---- Conexión a base de datos ----
def get_db() -> Connection:
    db = getattr(g, "_database", None)
    if db is None:
        db = g._database = _conectar()
    return db


@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, "_database", None)
    if db is not None:
        db.close()


# ---- Función para mostrar el usuario en la barra ----
def render_with_user(filename, **kwargs):
    return render_template(filename, **kwargs)


# ---- Imágenes de proyectos (varias por proyecto) ----
# Se guardan como data URL en la tabla proyecto_imagenes y se sirven desde
# /proyectos/imagen/<id>, así el HTML no carga megas de base64 (Vercel corta en 4.5 MB).
_tabla_imagenes_lista = False


def asegurar_tabla_imagenes(conn):
    """Crea proyecto_imagenes la primera vez y copia ahí la imagen de los proyectos existentes."""
    global _tabla_imagenes_lista
    if _tabla_imagenes_lista:
        return
    with conn.cursor(row_factory=tuple_row) as cur:
        # El candado evita que dos instancias de Vercel creen/copien a la vez.
        cur.execute("SELECT pg_advisory_xact_lock(724501)")
        cur.execute("SELECT to_regclass('public.proyecto_imagenes')")
        if cur.fetchone()[0] is None:
            cur.execute(
                """
                CREATE TABLE proyecto_imagenes (
                    id SERIAL PRIMARY KEY,
                    proyecto_id INTEGER NOT NULL REFERENCES proyectos(id) ON DELETE CASCADE,
                    imagen TEXT NOT NULL,
                    orden INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            cur.execute(
                "CREATE INDEX idx_proyecto_imagenes_proyecto ON proyecto_imagenes (proyecto_id, orden, id)"
            )
            cur.execute(
                "INSERT INTO proyecto_imagenes (proyecto_id, imagen, orden) "
                "SELECT id, imagen_url, 0 FROM proyectos WHERE imagen_url <> ''"
            )
    conn.commit()
    _tabla_imagenes_lista = True


def leer_imagenes_subidas():
    """Convierte las imágenes del formulario (campo múltiple 'imagenes' o el antiguo 'imagen') a data URL."""
    archivos = request.files.getlist("imagenes") + request.files.getlist("imagen")
    imagenes = []
    for archivo in archivos:
        if not archivo or not archivo.filename:
            continue
        mime_type = archivo.mimetype or "image/jpeg"
        if not mime_type.startswith("image/"):
            continue
        contenido = archivo.read()
        if contenido:
            imagenes.append(f"data:{mime_type};base64,{base64.b64encode(contenido).decode('utf-8')}")
    return imagenes


def guardar_imagenes(conn, proyecto_id, imagenes):
    """Agrega imágenes al final de la galería del proyecto (sin hacer commit)."""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT COALESCE(MAX(orden), -1) + 1 FROM proyecto_imagenes WHERE proyecto_id = %s",
            (proyecto_id,),
        )
        siguiente = cur.fetchone()[0]
        cur.executemany(
            "INSERT INTO proyecto_imagenes (proyecto_id, imagen, orden) VALUES (%s, %s, %s)",
            [(proyecto_id, imagen, siguiente + i) for i, imagen in enumerate(imagenes)],
        )


def imagenes_por_proyecto(conn):
    """{proyecto_id: [id_imagen, ...]} en el orden de la galería (la primera es la portada)."""
    galerias = {}
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT proyecto_id, id FROM proyecto_imagenes ORDER BY orden, id")
        for proyecto_id, imagen_id in cur.fetchall():
            galerias.setdefault(proyecto_id, []).append(imagen_id)
    return galerias


# ---- Reseñas de Google (Places API) ----
# Requiere la variable de entorno GOOGLE_PLACES_API_KEY (configurarla en Vercel, nunca en el repo).
GOOGLE_PLACE_ID = os.environ.get("GOOGLE_PLACE_ID", "ChIJxzbSh5WXYoYRn0S62IxXRRw")
GOOGLE_MAPS_URL = (
    "https://www.google.com/maps/search/?api=1&query=San+Agust%C3%ADn+Cocinas+M%C3%A1rmol+y+Granito"
    f"&query_place_id={GOOGLE_PLACE_ID}"
)
GOOGLE_ESCRIBIR_RESENA_URL = f"https://search.google.com/local/writereview?placeid={GOOGLE_PLACE_ID}"
GOOGLE_RESENAS_TTL = 6 * 60 * 60  # segundos entre consultas a Google por instancia
_cache_google = {"datos": None, "expira": 0.0}


def obtener_resenas_google():
    """Calificación, total y reseñas (Google entrega máx. 5). None si no hay API key o Google falla."""
    api_key = os.environ.get("GOOGLE_PLACES_API_KEY")
    if not api_key:
        return None

    ahora = time.time()
    if ahora < _cache_google["expira"]:
        return _cache_google["datos"]

    peticion = urllib.request.Request(
        f"https://places.googleapis.com/v1/places/{GOOGLE_PLACE_ID}?languageCode=es",
        headers={
            "X-Goog-Api-Key": api_key,
            "X-Goog-FieldMask": "rating,userRatingCount,reviews,googleMapsUri",
        },
    )
    try:
        with urllib.request.urlopen(peticion, timeout=6) as respuesta:
            lugar = json.load(respuesta)
    except Exception as e:
        detalle = e.read()[:300] if isinstance(e, urllib.error.HTTPError) else ""
        print("Error consultando reseñas de Google:", type(e).__name__, e, detalle)
        # Reintenta en 10 minutos; mientras tanto se usa el último resultado bueno (si hay).
        _cache_google["expira"] = ahora + 600
        return _cache_google["datos"]

    resenas = []
    for r in lugar.get("reviews", []):
        autor = r.get("authorAttribution", {})
        resenas.append(
            {
                "autor": autor.get("displayName", "Cliente de Google"),
                "autor_url": autor.get("uri"),
                "foto": autor.get("photoUri"),
                "calificacion": int(r.get("rating", 0)),
                "texto": (r.get("text") or r.get("originalText") or {}).get("text", ""),
                "fecha": r.get("relativePublishTimeDescription", ""),
            }
        )

    datos = {
        "calificacion": lugar.get("rating"),
        "total": lugar.get("userRatingCount", 0),
        "maps_url": lugar.get("googleMapsUri") or GOOGLE_MAPS_URL,
        "resenas": resenas,
    }
    _cache_google.update(datos=datos, expira=ahora + GOOGLE_RESENAS_TTL)
    return datos


# ---- Rutas HTML ----
@app.route("/")
def index():
    return render_with_user("index.html")


@app.route("/about")
@app.route("/about.html")
def about():
    return render_with_user("about.html")


@app.route("/referencias")
@app.route("/referencias.html")
def referencias():
    # Las referencias públicas vienen solo de Google; las reseñas antiguas de la
    # tabla 'reviews' siguen guardadas y visibles en el panel de administración.
    return render_with_user(
        "referencias.html",
        google=obtener_resenas_google(),
        maps_url=GOOGLE_MAPS_URL,
        escribir_resena_url=GOOGLE_ESCRIBIR_RESENA_URL,
    )


@app.route("/contacto", methods=["GET", "POST"])
@app.route("/contacto.html", methods=["GET", "POST"])
def contacto():
    if request.method == "POST":
        nombre = request.form.get("nombre", "").strip()
        correo = request.form.get("correo", "").strip()
        telefono = request.form.get("telefono", "").strip()
        proyecto = request.form.get("proyecto", "").strip()
        mensaje = request.form.get("mensaje", "").strip()

        RESEND_API_KEY = os.environ.get("RESEND_API_KEY")
        RECEIVER_EMAIL = os.environ.get("RECEIVER_EMAIL", "angelyoussef621@gmail.com")

        if not RESEND_API_KEY:
            return render_template_string("""
                <div style='text-align:center;margin-top:100px;font-family:Poppins,Arial,sans-serif;'>
                    <h3 style='color:#bfa888;'>⚠️ Error de configuración</h3>
                    <p>No está configurada la variable RESEND_API_KEY en Vercel.</p>
                    <a href='/contacto' style='color:#bfa888;'>Volver</a>
                </div>
            """)

        subject = f"Solicitud de contacto - {nombre or 'Sin nombre'}"
        html_content = """
        <html>
        <body style="font-family: Poppins, Arial, sans-serif; background:#f6f6f6; padding:20px;">
          <div style="max-width:700px;margin:20px auto;background:#ffffff;border-radius:8px;padding:22px;box-shadow:0 10px 30px rgba(0,0,0,0.08);">
            <h2 style="color:#bfa888;margin-bottom:6px;">Nueva solicitud de contacto</h2>
            <p style="color:#333;margin-top:0;">Has recibido un nuevo mensaje desde el formulario de contacto del sitio web.</p>
            <table style="width:100%;margin-top:12px;border-collapse:collapse;">
              <tr><td style="padding:8px;border-top:1px solid #eee;"><strong>Nombre</strong></td><td style="padding:8px;border-top:1px solid #eee;">{NOMBRE}</td></tr>
              <tr><td style="padding:8px;border-top:1px solid #eee;"><strong>Correo</strong></td><td style="padding:8px;border-top:1px solid #eee;">{CORREO}</td></tr>
              <tr><td style="padding:8px;border-top:1px solid #eee;"><strong>Teléfono</strong></td><td style="padding:8px;border-top:1px solid #eee;">{TELEFONO}</td></tr>
              <tr><td style="padding:8px;border-top:1px solid #eee;"><strong>Tipo de proyecto</strong></td><td style="padding:8px;border-top:1px solid #eee;">{PROYECTO}</td></tr>
            </table>

            <h4 style="margin-top:18px;margin-bottom:8px;color:#333;">Mensaje</h4>
            <div style="background:#fafafa;border:1px solid #f0f0f0;padding:12px;border-radius:6px;color:#333;">
              {MENSAJE}
            </div>

            <p style="font-size:12px;color:#777;margin-top:18px;">Enviado automáticamente desde el formulario de contacto — San Agustín Cocinas.</p>
          </div>
        </body>
        </html>
        """.format(
            NOMBRE=(nombre or "—"),
            CORREO=(correo or "—"),
            TELEFONO=(telefono or "—"),
            PROYECTO=(proyecto or "—"),
            MENSAJE=(mensaje.replace("\n", "<br>") if mensaje else "<em>Sin mensaje</em>"),
        )

        resend.api_key = RESEND_API_KEY

        email_params = {
            "from": "San Agustín Cocinas <contacto@sanagustincocinas.com>",
            "to": [RECEIVER_EMAIL],
            "subject": subject,
            "html": html_content,
        }

        if correo:
            email_params["reply_to"] = correo

        file = request.files.get("archivo")
        if file and getattr(file, "filename", None):
            file_bytes = file.read()
            if file_bytes:
                email_params["attachments"] = [
                    {"filename": file.filename, "content": list(file_bytes)}
                ]

        try:
            resend.Emails.send(email_params)
            return redirect(url_for("contacto") + "?exito=1")
        except Exception as e:
            print("Error enviando correo con Resend:", type(e).__name__, e)
            return render_template_string("""
                <div style='text-align:center;margin-top:100px;font-family:Poppins,Arial,sans-serif;'>
                    <h3 style='color:#bfa888;'>⚠️ Error al enviar el mensaje</h3>
                    <p>Ocurrió un problema al intentar enviar el correo. Por favor, intenta de nuevo más tarde.</p>
                    <a href='/contacto' style='color:#bfa888;'>Volver</a>
                </div>
            """)

    return render_with_user("contacto.html")


@app.route("/admin")
def admin():
    if "usuario" not in session:
        return redirect(url_for("login"))
        
    try:
        conn = get_db_connection()
        asegurar_tabla_imagenes(conn)
        cursor = conn.cursor()

        # Consultar proyectos (sin las imágenes en base64; se cargan por URL)
        cursor.execute("SELECT id, titulo, descripcion, fecha FROM proyectos ORDER BY id DESC")
        proyectos = cursor.fetchall()
        galerias = imagenes_por_proyecto(conn)
        for proyecto in proyectos:
            proyecto["imagenes"] = galerias.get(proyecto["id"], [])

        # Consultar reseñas de la tabla 'reviews'
        cursor.execute("SELECT * FROM reviews ORDER BY id DESC")
        referencias = cursor.fetchall()
        
        cursor.close()
        conn.close()
    except Exception as e:
        print(f"Error al consultar la base de datos: {e}")
        proyectos = []
        referencias = []
        
    return render_with_user("admin.html", proyectos=proyectos, referencias=referencias)


@app.route('/admin/referencias/eliminar/<int:id>', methods=['POST'])
def eliminar_referencia(id):
    if "usuario" not in session:
        return redirect(url_for("login"))
        
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Borrado en la tabla 'reviews'
        cursor.execute("DELETE FROM reviews WHERE id = %s", (id,))
        conn.commit()
        
        cursor.close()
        conn.close()
        print(f"Reseña con ID {id} eliminada correctamente.")
        
    except Exception as e:
        print(f"Error al eliminar la reseña: {e}")
        
    return redirect(url_for('admin', vista='vista-lista-referencias'))

@app.route('/admin/proyectos/eliminar/<int:id>', methods=['POST'])
def eliminar_proyecto(id):
    if "usuario" not in session:
        return redirect(url_for("login"))
        
    try:
        conn = get_db_connection()
        cursor = conn.cursor()
        
        # Ejecutamos el borrado filtrando por el ID de tu tabla
        cursor.execute("DELETE FROM proyectos WHERE id = %s", (id,))
        conn.commit() 
        
        cursor.close()
        conn.close()
        print(f"Proyecto con ID {id} eliminado con éxito")
        
    except Exception as e:
        print(f"Ocurrió un error al eliminar: {e}")
        
    return redirect(url_for('admin', vista='vista-eliminar-proyecto'))

@app.route('/admin/proyectos/editar/<int:id>', methods=['POST'])
def editar_proyecto(id):
    if "usuario" not in session:
        return redirect(url_for("login"))
        
    # Recibimos los datos del formulario (Modal)
    titulo = request.form.get('titulo')
    fecha = request.form.get('fecha')
    descripcion = request.form.get('descripcion')
    quitar = [int(i) for i in request.form.getlist('eliminar_imagenes') if i.isdigit()]
    nuevas = leer_imagenes_subidas()

    try:
        conn = get_db_connection()
        asegurar_tabla_imagenes(conn)
        cursor = conn.cursor()

        # Quitamos las imágenes marcadas (solo si pertenecen a este proyecto)
        if quitar:
            cursor.execute(
                "DELETE FROM proyecto_imagenes WHERE proyecto_id = %s AND id = ANY(%s)",
                (id, quitar),
            )

        # Agregamos las nuevas al final de la galería
        if nuevas:
            guardar_imagenes(conn, id, nuevas)

        # Actualizamos textos; imagen_url guarda la portada (primera imagen) por compatibilidad
        cursor.execute("""
            UPDATE proyectos
            SET titulo = %s, fecha = %s, descripcion = %s,
                imagen_url = COALESCE(
                    (SELECT imagen FROM proyecto_imagenes
                     WHERE proyecto_id = proyectos.id ORDER BY orden, id LIMIT 1),
                    imagen_url)
            WHERE id = %s
        """, (titulo, fecha, descripcion, id))

        conn.commit()
        cursor.close()
        conn.close()
        print(f"Proyecto {id} actualizado correctamente.")

    except Exception as e:
        print(f"Error al editar el proyecto: {e}")

    return redirect(url_for('admin', vista='vista-editar-lista'))

def verificar_password(guardada, ingresada):
    """Devuelve (es_correcta, hay_que_cifrarla)."""
    guardada = guardada or ""
    if guardada.startswith(("scrypt:", "pbkdf2:")):
        return check_password_hash(guardada, ingresada), False
    # Contraseña antigua en texto plano: se compara y, si coincide, se guarda cifrada.
    correcta = hmac.compare_digest(guardada.encode(), ingresada.encode())
    return correcta, correcta


@app.route("/login", methods=["GET", "POST"])
@app.route("/login.html", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        usuario_input = request.form["usuario"]
        password_input = request.form["password"]

        try:
            db = get_db()
            cursor = db.cursor()
            cursor.execute(
                "SELECT id, usuario, password FROM usuarios WHERE usuario = %s",
                (usuario_input,),
            )
            user = cursor.fetchone()
            correcta, cifrar = (
                verificar_password(user[2], password_input)
                if user and password_input
                else (False, False)
            )
            if cifrar:
                cursor.execute(
                    "UPDATE usuarios SET password = %s WHERE id = %s",
                    (generate_password_hash(password_input), user[0]),
                )
                db.commit()
            cursor.close()

            if correcta:
                session["usuario"] = user[1]
                return redirect(url_for("admin"))
            else:
                return render_with_user("login.html", error="Credenciales incorrectas")

        except Exception as e:
            return render_with_user(
                "login.html", error=f"Error de base de datos: {str(e)}"
            )

    return render_with_user("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("index"))


# ---- RUTA PÚBLICA: Mostrar todos los proyectos ----
@app.route("/proyectos")
@app.route("/proyectos.html")
def proyectos():
    db = get_db()
    asegurar_tabla_imagenes(db)
    cursor = db.cursor()
    cursor.execute(
        "SELECT id, titulo, descripcion, date(fecha) FROM proyectos ORDER BY fecha DESC, id DESC"
    )
    proyectos_db = cursor.fetchall()
    cursor.close()
    galerias = imagenes_por_proyecto(db)

    lista_proyectos = []
    for p in proyectos_db:
        lista_proyectos.append(
            {
                "id": p[0],
                "titulo": p[1],
                "descripcion": p[2],
                "fecha": str(p[3]),
                "imagenes": [
                    url_for("imagen_proyecto", imagen_id=i) for i in galerias.get(p[0], [])
                ],
            }
        )

    return render_with_user("proyectos.html", proyectos=lista_proyectos)


@app.route("/proyectos/imagen/<int:imagen_id>")
def imagen_proyecto(imagen_id):
    db = get_db()
    asegurar_tabla_imagenes(db)
    with db.cursor() as cursor:
        cursor.execute("SELECT imagen FROM proyecto_imagenes WHERE id = %s", (imagen_id,))
        fila = cursor.fetchone()
    if not fila:
        abort(404)

    imagen = fila[0]
    if imagen.startswith(("http://", "https://")):
        return redirect(imagen)
    if not imagen.startswith("data:") or ";base64," not in imagen:
        abort(404)

    cabecera, contenido = imagen.split(",", 1)
    mime_type = cabecera[len("data:"):].split(";")[0] or "image/jpeg"
    respuesta = Response(base64.b64decode(contenido), mimetype=mime_type)
    # Cada id de imagen nunca cambia de contenido: se puede cachear un año en el navegador y en Vercel.
    respuesta.headers["Cache-Control"] = "public, max-age=31536000, s-maxage=31536000, immutable"
    return respuesta


# ---- RUTAS ADMIN: Gestión de proyectos ----
@app.route("/admin/proyectos/crear", methods=["POST"])
def admin_crear_proyecto():
    if "usuario" not in session:
        return redirect(url_for("login"))

    titulo = request.form.get("titulo", "").strip()
    descripcion = request.form.get("descripcion", "").strip()
    fecha = request.form.get("fecha")
    imagenes = leer_imagenes_subidas()

    if not titulo or not imagenes:
        return redirect(url_for("admin") + "?error=campos_requeridos")

    db = get_db()
    asegurar_tabla_imagenes(db)
    cursor = db.cursor()
    # imagen_url guarda la portada (primera imagen) por compatibilidad; la galería va en proyecto_imagenes
    if fecha:
        cursor.execute(
            "INSERT INTO proyectos (titulo, descripcion, fecha, imagen_url) VALUES (%s, %s, %s, %s) RETURNING id",
            (titulo, descripcion, fecha, imagenes[0]),
        )
    else:
        cursor.execute(
            "INSERT INTO proyectos (titulo, descripcion, imagen_url) VALUES (%s, %s, %s) RETURNING id",
            (titulo, descripcion, imagenes[0]),
        )
    proyecto_id = cursor.fetchone()[0]
    guardar_imagenes(db, proyecto_id, imagenes)

    db.commit()
    cursor.close()

    return redirect(url_for("admin") + "?exito=proyecto_creado")


@app.route("/admin/proyectos/eliminar/<int:proyecto_id>", methods=["POST"])
def admin_eliminar_proyecto(proyecto_id):
    if "usuario" not in session:
        return redirect(url_for("login"))

    db = get_db()
    cursor = db.cursor()
    cursor.execute("DELETE FROM proyectos WHERE id = %s", (proyecto_id,))
    db.commit()
    cursor.close()

    return redirect(url_for("admin") + "?exito=proyecto_eliminado")


# ---- Archivos estáticos ----
@app.route("/static/<path:path>")
def static_files(path):
    return send_from_directory("static", path)


@app.route("/Bootstrap/<path:path>")
def bootstrap_files(path):
    return send_from_directory("Bootstrap", path)


# ---- Fallback para cualquier otra página HTML ----
@app.route("/<path:filename>")
def serve_html(filename):
    template_path = os.path.join(app.template_folder or "templates", filename)
    if filename.endswith(".html") and os.path.isfile(template_path):
        return render_with_user(filename)
    return "Página no encontrada", 404


if __name__ == "__main__":
    app.run(debug=True)