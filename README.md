# San Agustín Cocinas

Sitio web Flask de San Agustín Cocinas.

## Ejecución local

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

La aplicación queda disponible en `http://127.0.0.1:5000`.

## Despliegue en Vercel

El proyecto incluye `vercel.json` y `api/index.py`, que indican a Vercel que debe ejecutar la aplicación Flask. En el proyecto de Vercel configura estas variables de entorno:

- `SECRET_KEY`: una clave aleatoria para las sesiones.
- `DATABASE_URL`: cadena de conexión de Neon. La pone y la actualiza la integración de Neon en Vercel (también cuando se rota la contraseña), así que no hace falta copiarla a mano.
- `DATABASE_NAME`: base de datos de este sitio dentro del proyecto de Neon (`neondb`). Es necesaria porque el `DATABASE_URL` de la integración apunta a otra base del mismo proyecto.
- `EMAIL_USER`, `EMAIL_PASS` y, opcionalmente, `RECEIVER_EMAIL`: para el formulario de contacto.
- `GOOGLE_PLACES_API_KEY`: API key de Google Cloud con **Places API (New)** habilitada. La página Referencias la usa para mostrar la calificación y las reseñas de Google del negocio (Google entrega como máximo 5 reseñas). Sin esta variable, la página muestra solo los enlaces a Google. No la guardes en archivos del repositorio.
- `GOOGLE_PLACE_ID` (opcional): Place ID del negocio; por defecto `ChIJxzbSh5WXYoYRn0S62IxXRRw` (San Agustín Cocinas Mármol y Granito).

### Imágenes de proyectos

Cada proyecto puede tener varias imágenes (tabla `proyecto_imagenes`, que la app crea sola la primera vez y en la que copia la imagen de los proyectos existentes). El panel de administración reduce y comprime las fotos en el navegador antes de subirlas, porque Vercel acepta como máximo ~4.5 MB por envío.

### Contraseña del panel de administración

Las contraseñas de la tabla `usuarios` se guardan cifradas (hash de Werkzeug). Para cambiar una, se puede escribir la nueva en texto plano desde el editor SQL de Neon (base `neondb`):

```sql
UPDATE usuarios SET password = 'nueva-contraseña' WHERE usuario = 'tu-usuario';
```

La primera vez que se inicia sesión con ella, la aplicación la reemplaza por su versión cifrada. Después de cambiarla, borra esa consulta del historial del editor SQL.

No es necesario establecer un framework desde el panel: Vercel detecta la función Python definida en `api/index.py`.

La aplicación conserva SQLite para desarrollo local. Vercel no ofrece almacenamiento persistente en el sistema de archivos de una función serverless, así que las altas de reseñas y cualquier cambio en `sanagustin.db` no deben considerarse permanentes en producción. Para conservar esos datos hay que conectar una base de datos externa antes de habilitar esa funcionalidad en producción.