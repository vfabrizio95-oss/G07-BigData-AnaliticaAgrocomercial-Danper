"""Portal web de la plataforma Danper: carga de datos nuevos y estado del pipeline.

Corre en el master detrás de nginx (infra/aws/conf/nginx-danper.conf), que
publica en la misma URL:
    /            tablero de Grafana (solo lectura, sin iniciar sesión)
    /carga       subir archivos nuevos y descargar datos sintéticos (con contraseña)
    /estado      avance del pipeline con el último archivo recibido
    /api/estado  lo mismo en JSON, para un evaluador automático

Los archivos se suben al bucket S3 (s3://<bucket>/datasets/<fuente>/). Desde
ahí el servicio danper-ingesta los copia al master y run_pipeline.py los lleva
por Bronze, Silver, Gold, el modelo (aplicar) y PostgreSQL.

Configuración (variables de entorno):
    DANPER_PORTAL_MODO   "aws" (por defecto) o "local": en local los archivos se
                         copian a DANPER_DATASETS en vez de subirse a S3
    DANPER_PORTAL_CLAVE  contraseña de /carga; en AWS se lee de Parameter Store
                         (/danper/portal/clave) si no se define
    DANPER_BUCKET        bucket; en AWS se lee de /danper/s3/bucket si no se define
    AWS_DEFAULT_REGION   región de AWS (el instalador la fija)

Uso local de prueba:
    DANPER_PORTAL_MODO=local DANPER_PORTAL_CLAVE=prueba \\
        .venv/bin/flask --app web/portal.py run --port 8000
En el master lo ejecuta el servicio danper-portal (infra/aws/instalar_portal.sh).
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import hmac
import os
import re
import shutil
import sys
import time
import zipfile

from flask import (Flask, flash, jsonify, redirect, render_template, request,
                   send_file, session, url_for)

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import config  # noqa: E402
import estado  # noqa: E402
from extractor_agroindustria import extraer_agroindustria  # noqa: E402
from generar_demo_agroindustria import generar  # noqa: E402
from extractor_agricola import extraer_datos_agricolas  # noqa: E402

MODO = os.environ.get("DANPER_PORTAL_MODO", "aws")
USUARIO = "admin"
MAX_MB = 20          # por archivo
MAX_ARCHIVOS = 15    # por carga (las 12 provincias de una campaña caben en una)
MAX_TOTAL_MB = 60    # por carga (nginx admite hasta 65 MB)
MESES_SINTETICOS = (1, 2, 3, 6, 12)
HORA_PERU = timezone(timedelta(hours=-5))  # Perú no usa horario de verano
GMML = re.compile(r"mercado-mayorista-de-lima-(\d{2})-(\d{2})-(\d{4})\.pdf$", re.IGNORECASE)
# Producción provincial de la Gerencia Regional: "PROVINCIA VIRU_2025-2026.xlsx"
PRODUCCION = re.compile(r"^PROVINCIA (.+)_(\d{4})-(\d{4})\.xlsx$", re.IGNORECASE)
PRODUCTORES = re.compile(r"mercado-mayorista-de-productores-(\d{2})-(\d{2})-(\d{4})\.pdf$",
                         re.IGNORECASE)

app = Flask(__name__)
app.secret_key = os.urandom(32)  # un solo proceso (gunicorn -w 1): las sesiones no se pierden
app.config["MAX_CONTENT_LENGTH"] = (MAX_TOTAL_MB + 1) * 1024 * 1024

MESES = ("ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic")
CULTIVOS = {"ALCACHOFA": "Alcachofa", "ESPARRAGO": "Espárrago"}


# ------------------------------------------------------------------ formato para las páginas
@app.template_filter("hora_peru")
def hora_peru(texto, formato="completo"):
    """ISO en UTC -> hora de Perú: '28 nov 2026, 01:50:03' (completo), '01:50:03' (hora) o '28 nov 2026' (fecha)."""
    try:
        f = datetime.fromisoformat(texto).astimezone(HORA_PERU)
    except (TypeError, ValueError):
        return texto or "-"
    hora, fecha = f"{f:%H:%M:%S}", f"{f.day} {MESES[f.month - 1]} {f.year}"
    return {"hora": hora, "fecha": fecha}.get(formato, f"{fecha}, {hora}")


@app.template_filter("etapa")
def etapa(nombre):
    """'Silver mercado_productores (1 archivo/s)' -> 'Silver Mercado de Productores (1 archivo)'."""
    nombre = re.sub(r"\((\d+) archivo/s\)",
                    lambda m: f"({m.group(1)} {'archivo' if m.group(1) == '1' else 'archivos'})", str(nombre))
    nombre = nombre.replace("mercado_productores", "Mercado de Productores").replace("_", " ")
    return nombre.replace("Modelo (aplicar)", "Modelo (se aplica)")


@app.template_filter("mes")
def mes(texto):
    """'2025-01' o '2025-01-01' -> 'ene 2025'."""
    try:
        anio, numero = str(texto).split("-")[:2]
        return f"{MESES[int(numero) - 1]} {anio}"
    except (ValueError, IndexError):
        return texto


@app.template_filter("toneladas")
def toneladas(valor):
    try:
        return f"{float(valor):,.0f}".replace(",", " ")
    except (TypeError, ValueError):
        return "-"


@app.template_filter("duracion")
def duracion(segundos):
    """332.2 -> '5 min 32 s'."""
    try:
        total = round(float(segundos))
    except (TypeError, ValueError):
        return "-"
    minutos, resto = divmod(total, 60)
    return f"{minutos} min {resto} s" if minutos else f"{resto} s"


@app.template_filter("cultivo")
def cultivo(nombre):
    return CULTIVOS.get(str(nombre).upper(), str(nombre).capitalize())


@app.template_filter("archivo_corto")
def archivo_corto(ruta):
    """Ruta en datasets/ -> (tipo, descripción corta) para mostrar en /estado."""
    nombre = str(ruta).rsplit("/", 1)[-1]
    for patron, tipo in ((GMML, "GMML"), (PRODUCTORES, "Mercado de Productores")):
        m = patron.search(nombre)
        if m:
            return tipo, f"Reporte del {m.group(1)}/{m.group(2)}/{m.group(3)}"
    m = re.search(r"(ALCACHOFA|ESPARRAGO) (\d{4}) DEMO (\d{2})-(\d{2})", nombre, re.IGNORECASE)
    if m:
        meses = f"{MESES[int(m.group(3)) - 1]}–{MESES[int(m.group(4)) - 1]} {m.group(2)}"
        return "Sintético", f"{cultivo(m.group(1))}, {meses}"
    m = PRODUCCION.search(nombre)
    if m:
        return "Producción", f"{m.group(1).replace('_', ' ').title()}, campaña {m.group(2)}-{m.group(3)}"
    if nombre.lower().endswith(".xlsx"):
        return "Ingreso a planta", nombre
    return "Archivo", nombre


# ------------------------------------------------------------------ AWS
_aws = {}


def parametro(nombre):
    import boto3
    ssm = _aws.setdefault("ssm", boto3.client("ssm"))
    return ssm.get_parameter(Name=nombre, WithDecryption=True)["Parameter"]["Value"]


def bucket():
    if "bucket" not in _aws:
        _aws["bucket"] = os.environ.get("DANPER_BUCKET") or parametro("/danper/s3/bucket")
    return _aws["bucket"]


def clave_portal():
    if "clave" not in _aws:
        _aws["clave"] = os.environ.get("DANPER_PORTAL_CLAVE") or parametro("/danper/portal/clave")
    return _aws["clave"]


def s3():
    import boto3
    return _aws.setdefault("s3", boto3.client("s3"))


def guardar(origen, relativo):
    """Deja el archivo en datasets/<relativo>: S3 en AWS, la carpeta local en modo local."""
    if MODO == "local":
        destino = config.DATASETS / relativo
        destino.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origen, destino)
        return str(destino)
    s3().upload_file(str(origen), bucket(), f"datasets/{relativo}")
    return f"s3://{bucket()}/datasets/{relativo}"


def nombres_demo():
    """Nombres de los Excel DEMO ya cargados (para elegir los meses siguientes)."""
    if MODO == "local":
        carpeta = config.DATASETS / "agroindustria"
        return [p.name for p in carpeta.glob("*DEMO*")] if carpeta.is_dir() else []
    pagina = s3().list_objects_v2(Bucket=bucket(), Prefix="datasets/agroindustria/")
    return [o["Key"].rsplit("/", 1)[-1] for o in pagina.get("Contents", []) if "DEMO" in o["Key"]]


# ------------------------------------------------------------------ registro de cargas
def registrar_carga(archivos, origen):
    cargas = estado.leer("cargas") or []
    cargas.insert(0, {"recibido": estado.ahora(), "origen": origen, "archivos": archivos})
    estado.escribir("cargas", cargas[:20])


def resumen_estado():
    """Todo lo que muestra /estado, en un diccionario (también es /api/estado)."""
    pipeline = estado.leer("pipeline") or {}
    modelo = estado.leer("modelo") or {}
    cargas = estado.leer("cargas") or []
    ahora = datetime.now(timezone.utc)

    def fecha(texto):
        try:
            return datetime.fromisoformat(texto)
        except (TypeError, ValueError):
            return None

    revision = fecha(pipeline.get("ultima_revision"))
    intervalo = pipeline.get("vigilando_cada_s") or 60
    servicio_activo = bool(revision and ahora - revision < timedelta(seconds=3 * intervalo + 120))

    ultima_carga = cargas[0] if cargas else None
    fase = pipeline.get("estado", "sin corridas")
    if ultima_carga and fase != "procesando":
        inicio = fecha(pipeline.get("inicio"))
        recibido = fecha(ultima_carga["recibido"])
        if recibido and (inicio is None or recibido > inicio):
            fase = "esperando la sincronización con S3 (hasta 2 min)"

    return {
        "consultado": ahora.isoformat(timespec="seconds"),
        "servicio_ingesta_activo": servicio_activo,
        "fase": fase,
        "ultima_carga": ultima_carga,
        "pipeline": pipeline,
        "modelo": modelo,
        "tablero": "/",
        "ayuda": ("Tras subir un archivo, la fase pasa a 'procesando' en menos de 2 minutos y a "
                  "'terminado' unos 4 minutos después; entonces el tablero (/) ya muestra el dato nuevo."),
    }


# ------------------------------------------------------------------ validación
def validar(fuente, ruta, nombre):
    """Devuelve (ruta relativa en datasets/, detalle) o lanza ValueError con un mensaje claro."""
    if ruta.stat().st_size > MAX_MB * 1024 * 1024:
        raise ValueError(f"El archivo supera {MAX_MB} MB.")
    cabecera = ruta.read_bytes()[:4]
    if fuente == "abastecimiento":
        if not nombre.lower().endswith(".pdf") or cabecera != b"%PDF":
            raise ValueError("se espera un PDF de MIDAGRI.")
        m = GMML.search(nombre)
        if m:
            return f"abastecimiento/gmml_{m.group(3)}/{nombre}", "Reporte diario del GMML"
        m = PRODUCTORES.search(nombre)
        if m:
            return (f"abastecimiento/mercado_productores/{m.group(3)}/{nombre}",
                    "Reporte del Mercado de Productores de Santa Anita")
        raise ValueError("el nombre del PDF debe ser el que publica MIDAGRI, terminado en "
                         "'...-mercado-mayorista-de-lima-DD-MM-AAAA.pdf' (GMML) o "
                         "'...-mercado-mayorista-de-productores-DD-MM-AAAA.pdf' "
                         "(Mercado de Productores).")
    if fuente == "agroindustria":
        if not nombre.lower().endswith(".xlsx") or cabecera != b"PK\x03\x04":
            raise ValueError("Para el ingreso a planta se espera un Excel .xlsx.")
        if not re.search(r"ALCACHOFA|ESPARRAGO", nombre, re.IGNORECASE):
            raise ValueError("El nombre del Excel debe contener ALCACHOFA o ESPARRAGO.")
        with TemporaryDirectory() as carpeta:
            copia = Path(carpeta) / nombre
            shutil.copyfile(ruta, copia)
            try:
                datos, _, _ = extraer_agroindustria(carpeta)
            except Exception as error:  # formato distinto al de la fuente oficial
                raise ValueError(f"El Excel no tiene el formato de la fuente: {error}") from error
        if datos.empty:
            raise ValueError("El Excel no tiene filas de ingreso a planta (cuadro 7 o 64) "
                             "con el formato de la fuente.")
        meses = sorted({f"{a}-{m:02d}" for a, m in zip(datos["anio"], datos["numero_mes"])})
        tipo = "Datos sintéticos de ingreso a planta" if "DEMO" in nombre.upper() else "Ingreso a planta"
        rango = meses[0] if len(meses) == 1 else f"{meses[0]} a {meses[-1]}"
        return f"agroindustria/{nombre}", f"{tipo} ({rango})"
    if fuente == "produccion":
        if cabecera != b"PK\x03\x04":
            raise ValueError("Para la producción agrícola se espera un Excel .xlsx.")
        m = PRODUCCION.search(nombre)
        with TemporaryDirectory() as carpeta:
            copia = Path(carpeta) / nombre
            shutil.copyfile(ruta, copia)
            try:
                datos = extraer_datos_agricolas(Path(carpeta))
            except Exception as error:  # formato distinto al de la fuente oficial
                raise ValueError(f"El Excel no tiene el formato de la fuente: {error}") from error
        if datos.empty:
            raise ValueError("El Excel no tiene filas de producción con el formato de la "
                             "Gerencia Regional de Agricultura.")
        return (f"produccion/{nombre}",
                f"Producción agrícola de {m.group(1).replace('_', ' ').title()}, "
                f"campaña {m.group(2)}-{m.group(3)}")
    raise ValueError("Fuente no admitida.")


def abrir_zip(ruta, destino):
    """Extrae los PDF y Excel de un .zip; devuelve [(nombre, ruta)]. Ignora carpetas y ocultos."""
    try:
        comprimido = zipfile.ZipFile(ruta)
    except zipfile.BadZipFile as error:
        raise ValueError("el .zip está dañado o no es un .zip.") from error
    destino.mkdir()
    extraidos = []
    with comprimido:
        for miembro in comprimido.infolist():
            nombre = Path(miembro.filename).name
            if miembro.is_dir() or nombre.startswith((".", "__")) or "__MACOSX" in miembro.filename:
                continue
            if len(extraidos) >= MAX_ARCHIVOS:
                raise ValueError(f"el .zip tiene más de {MAX_ARCHIVOS} archivos.")
            if miembro.file_size > MAX_MB * 1024 * 1024:
                raise ValueError(f"{nombre} supera {MAX_MB} MB.")
            nombre = limpiar_nombre(nombre)  # solo el nombre: nada fuera de la carpeta temporal
            salida = destino / nombre
            with comprimido.open(miembro) as origen, open(salida, "wb") as copia:
                shutil.copyfileobj(origen, copia)
            extraidos.append((nombre, salida))
    if not extraidos:
        raise ValueError("el .zip no tiene archivos PDF ni Excel.")
    return extraidos


def limpiar_nombre(nombre):
    nombre = Path(nombre or "").name
    nombre = re.sub(r"[^A-Za-z0-9 ._-]", "", nombre).strip()
    if not nombre:
        raise ValueError("Nombre de archivo vacío o no válido.")
    return nombre


# ------------------------------------------------------------------ páginas
def requiere_sesion():
    return session.get("usuario") == USUARIO


@app.get("/salud")
def salud():
    return "ok"


@app.get("/carga")
def carga():
    if not requiere_sesion():
        return render_template("ingresar.html")
    return render_template("carga.html", max_mb=MAX_MB, max_archivos=MAX_ARCHIVOS,
                           max_total_mb=MAX_TOTAL_MB, meses_sinteticos=MESES_SINTETICOS,
                           demos=sorted(nombres_demo()))


@app.post("/carga/ingresar")
def ingresar():
    usuario = request.form.get("usuario", "")
    clave = request.form.get("clave", "")
    if usuario == USUARIO and hmac.compare_digest(clave.encode(), clave_portal().encode()):
        session["usuario"] = USUARIO
        return redirect(url_for("carga"))
    time.sleep(1)  # frena los intentos repetidos
    flash("Usuario o contraseña incorrectos.", "error")
    return redirect(url_for("carga"))


@app.post("/carga/salir")
def salir():
    session.clear()
    return redirect(url_for("carga"))


@app.post("/carga/archivo")
def subir_archivo():
    if not requiere_sesion():
        return redirect(url_for("carga"))
    archivos = [a for a in request.files.getlist("archivos") if a and a.filename]
    if not archivos:
        flash("Elige al menos un archivo.", "error")
        return redirect(url_for("carga"))

    aceptados, rechazados = [], []
    with TemporaryDirectory() as carpeta:
        # Se guardan en la carpeta temporal; un .zip (por ejemplo, el de datos
        # sintéticos) se abre y cada archivo de adentro cuenta como uno más.
        recibidos = []
        for archivo in archivos:
            try:
                nombre = limpiar_nombre(archivo.filename)
                ruta = Path(carpeta) / nombre
                archivo.save(ruta)
                if nombre.lower().endswith(".zip"):
                    recibidos += abrir_zip(ruta, Path(carpeta) / f"zip-{len(recibidos)}")
                else:
                    recibidos.append((nombre, ruta))
            except ValueError as error:
                rechazados.append(f"{archivo.filename}: {error}")
        if len(recibidos) > MAX_ARCHIVOS:
            flash(f"Se pueden subir hasta {MAX_ARCHIVOS} archivos por carga "
                  f"(contando los que vienen dentro de un .zip).", "error")
            return redirect(url_for("carga"))

        # Primero se validan todos; solo después se suben los válidos.
        validos = []
        for nombre, ruta in recibidos:
            try:
                # La fuente se reconoce por el tipo de archivo
                if nombre.lower().endswith(".pdf"):
                    fuente = "abastecimiento"
                elif nombre.lower().endswith(".xlsx") and PRODUCCION.search(nombre):
                    fuente = "produccion"
                elif nombre.lower().endswith(".xlsx"):
                    fuente = "agroindustria"
                else:
                    raise ValueError("tipo no admitido: solo PDF de MIDAGRI, Excel .xlsx "
                                     "de producción o de ingreso a planta, o un .zip "
                                     "con esos archivos.")
                relativo, detalle = validar(fuente, ruta, nombre)
                validos.append((ruta, relativo, detalle))
            except ValueError as error:
                rechazados.append(f"{nombre}: {error}")
        for ruta, relativo, detalle in validos:
            aceptados.append({"archivo": relativo, "detalle": detalle,
                              "destino": guardar(ruta, relativo)})

    for motivo in rechazados:
        flash(f"Rechazado: {motivo}", "error")
    if not aceptados:
        return redirect(url_for("carga"))
    registrar_carga(aceptados, f"{len(aceptados)} archivo(s) subido(s)")
    flash(f"{len(aceptados)} archivo(s) recibido(s): "
          + ", ".join(a["archivo"].rsplit("/", 1)[-1] for a in aceptados)
          + ". Se procesan juntos en una sola corrida; sigue su avance en esta página.", "ok")
    return redirect(url_for("pagina_estado"))


@app.post("/carga/sinteticos")
def descargar_sinteticos():
    """Genera los meses sintéticos siguientes y los entrega en un .zip para subirlos a mano.

    No se sube nada: el .zip (o los Excel de adentro) se cargan después con el
    formulario, como cualquier otro archivo. Los meses continúan desde el último
    archivo DEMO ya cargado, así que descargar dos veces sin subir da lo mismo.
    """
    if not requiere_sesion():
        return redirect(url_for("carga"))
    try:
        cantidad = int(request.form.get("meses", "3"))
    except ValueError:
        cantidad = 3
    if cantidad not in MESES_SINTETICOS:
        cantidad = 3
    carpeta = TemporaryDirectory()
    lineas = generar(carpeta.name, factor=1.1, continuar=True, nombres_previos=nombres_demo(),
                     cantidad=cantidad)
    excels = [Path(linea.partition(": ")[0]) for linea in lineas]
    m = re.search(r"(\d{4}) DEMO (\d{2})-(\d{2})", excels[0].name)
    nombre_zip = (f"datos_sinteticos_{m.group(1)}_{m.group(2)}-{m.group(3)}.zip" if m
                  else "datos_sinteticos.zip")
    ruta_zip = Path(carpeta.name) / nombre_zip
    with zipfile.ZipFile(ruta_zip, "w", zipfile.ZIP_DEFLATED) as comprimido:
        for excel in excels:
            comprimido.write(excel, excel.name)
    respuesta = send_file(ruta_zip, as_attachment=True, download_name=nombre_zip)
    respuesta.call_on_close(carpeta.cleanup)
    return respuesta


@app.get("/estado")
def pagina_estado():
    return render_template("estado.html", e=resumen_estado())


@app.get("/api/estado")
def api_estado():
    return jsonify(resumen_estado())


@app.errorhandler(413)
def demasiado_grande(_):
    flash(f"La carga supera {MAX_TOTAL_MB} MB en total.", "error")
    return redirect(url_for("carga"))
