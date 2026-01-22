"""
Bot de Consulta de Multas - CABA y Provincia de Buenos Aires
============================================================

Flujo:
    1. Obtiene patentes de Supabase (tabla vehiculos)
    2. Para cada patente:
        a. Consulta multas en CABA
        b. Consulta multas en Provincia de Buenos Aires
        c. Agrupa resultados en una sola colección
    3. Retorna colección unificada de todas las multas nuevas

Requisitos:
    pip install selenium webdriver-manager requests pdfplumber

Uso:
    python consulta_multas_unificado.py
"""

import os
import glob
import time
import json
import logging
import shutil
import requests
import pdfplumber
import re
import sys
import platform
from datetime import datetime
from typing import List, Optional, Tuple
from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.chrome.service import Service
from webdriver_manager.chrome import ChromeDriverManager
import os
import glob
import time
import logging
from datetime import datetime
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload
from googleapiclient.errors import HttpError
from dotenv import load_dotenv
import os

import os
import logging
from dataclasses import dataclass
from dotenv import load_dotenv

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError


# =============================================================================
# CARGA DE VARIABLES DE ENTORNO
# =============================================================================
load_dotenv()

# ==========================================
# CONFIGURACIÓN SLACK
# ==========================================
SLACK_BOT_TOKEN = os.getenv("SLACK_BOT_TOKEN")
CHANNEL_ID = os.getenv("SLACK_CHANNEL_ID")

# =============================================================================
# UTILIDADES
# =============================================================================
def env_bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "y", "on")

def env_int(name: str, default: int) -> int:
    val = os.getenv(name)
    if val is None or val.strip() == "":
        return default
    return int(val)

def ensure_dir(path: str):
    if path and not os.path.exists(path):
        os.makedirs(path, exist_ok=True)

# =============================================================================
# CONFIGURACIÓN DE LOGGING
# =============================================================================
LOG_DIR = os.getenv("LOG_DIR", "logs")
os.makedirs(LOG_DIR, exist_ok=True)

# Crear archivo de log con timestamp de ejecución
LOG_TIMESTAMP = datetime.now().strftime("%Y%m%d_%H%M%S")
LOG_FILE = os.path.join(LOG_DIR, f"bot_multas_{LOG_TIMESTAMP}.log")

# Configurar logging solo a nivel INFO (sin DEBUG)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler()
    ]
)

# Silenciar logs de librerías externas
logging.getLogger("selenium").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("requests").setLevel(logging.WARNING)
logging.getLogger("googleapiclient").setLevel(logging.WARNING)
logging.getLogger("slack_sdk").setLevel(logging.WARNING)
logging.getLogger("WDM").setLevel(logging.WARNING)

logger = logging.getLogger(__name__)

# =============================================================================
# CONTEXTO DE PATENTE PARA LOGS (Thread-Local)
# =============================================================================
_patente_context = threading.local()

def set_patente_context(patente: str):
    """Establece la patente actual para el contexto de logging."""
    _patente_context.patente = patente

def clear_patente_context():
    """Limpia el contexto de patente."""
    _patente_context.patente = None

def log(mensaje: str, nivel: str = "info"):
    """
    Log con contexto de patente automático.
    Formato: [PATENTE] mensaje
    """
    patente = getattr(_patente_context, 'patente', None)
    if patente:
        msg = f"[{patente}] {mensaje}"
    else:
        msg = mensaje

    if nivel == "error":
        logger.error(msg)
    elif nivel == "warning":
        logger.warning(msg)
    else:
        logger.info(msg)

# =============================================================================
# CONFIGURACIÓN GENERAL (NO SENSIBLE)
# =============================================================================
def get_absolute_path(path_str):
    """Convierte rutas relativas a absolutas basadas en el directorio de ejecución actual."""
    if not path_str:
        return None
    if os.path.isabs(path_str):
        return path_str
    # Obtener el directorio raíz del proyecto (asumiendo que este script está en modulos/)
    # Si se ejecuta desde main.py, os.getcwd() será la raíz.
    # Si queremos ser más robustos, podemos usar la ubicación de este archivo.
    base_dir = os.getcwd()
    return os.path.abspath(os.path.join(base_dir, path_str))

CREDENTIALS_FILE = get_absolute_path(os.getenv("CREDENTIALS_FILE"))

SHARED_DRIVE_ID = os.getenv("SHARED_DRIVE_ID")
FOLDER_ID_DRIVE = os.getenv("FOLDER_ID_DRIVE")
MOVER_SUBIDOS = env_bool("MOVER_SUBIDOS", True)

MAX_RETRIES = env_int("MAX_RETRIES", 3)
INITIAL_BACKOFF = env_int("INITIAL_BACKOFF", 2)

# Número de patentes a procesar en paralelo (cada una usa su propio Chrome)
MAX_WORKERS = env_int("MAX_WORKERS", 3)

SCOPES = ["https://www.googleapis.com/auth/drive"]

CHROME_DRIVER_LOCAL = os.getenv("CHROME_DRIVER_LOCAL") or None
CHROME_DRIVER_PATH = None

# =============================================================================
# CONFIGURACIÓN CENTRALIZADA (SENSIBLE)
# =============================================================================
@dataclass
class Config:
    ANTICAPTCHA_API_KEY: str = os.getenv("ANTICAPTCHA_API_KEY", "")

    SUPABASE_URL: str = os.getenv("SUPABASE_URL", "")
    SUPABASE_KEY: str = os.getenv("SUPABASE_KEY", "")

    MAX_REINTENTOS: int = env_int("MAX_REINTENTOS", 3)
    ESPERA_ENTRE_REINTENTOS: int = env_int("ESPERA_ENTRE_REINTENTOS", 5)

    URL_CABA: str = os.getenv("URL_CABA", "")
    URL_BA: str = os.getenv("URL_BA", "")

CONFIG: Config = None

# =============================================================================
# VALIDACIONES INICIALES
# =============================================================================
def validar_configuracion(ruta_descargas: str, ruta_subidos: str):
    errores = []

    if not os.path.isfile(CREDENTIALS_FILE or ""):
        errores.append("No existe CREDENTIALS_FILE")

    if not ruta_descargas:
        errores.append("ruta_descargas no definida en config.ini")
    else:
        ensure_dir(ruta_descargas)

    if MOVER_SUBIDOS:
        if not ruta_subidos:
            errores.append("ruta_carga no definida en config.ini")
        else:
            ensure_dir(ruta_subidos)

    if not CONFIG.SUPABASE_URL or not CONFIG.SUPABASE_KEY:
        errores.append("Credenciales de Supabase incompletas")

    if errores:
        for e in errores:
            logger.error(e)
        raise RuntimeError("Configuración inválida. Revisa config.ini y .env")

def conectar_drive():
    """Conecta a Google Drive usando Service Account con manejo de errores y reintentos."""
    logger.info("Iniciando conexión con Google Drive...")
    
    if not os.path.exists(CREDENTIALS_FILE):
        logger.critical(f"No se encontró el archivo de credenciales: {CREDENTIALS_FILE}")
        return None

    for intento in range(MAX_RETRIES):
        try:
            if intento > 0:
                logger.info(f"Reintentando conexión a Drive (Intento {intento+1}/{MAX_RETRIES})...")

            credentials = service_account.Credentials.from_service_account_file(
                CREDENTIALS_FILE,
                scopes=SCOPES
            )
            service = build('drive', 'v3', credentials=credentials)
            logger.info("Conexión establecida correctamente.")
            return service
            
        except Exception as e:
            logger.error(f"Error al conectar con Drive (Intento {intento+1}): {e}")
            if intento < MAX_RETRIES - 1:
                time.sleep(INITIAL_BACKOFF * (2 ** intento))
            else:
                logger.critical(f"Error fatal al conectar con Drive después de {MAX_RETRIES} intentos.")
                return None
    return None


def archivo_existe_en_drive(service, nombre_archivo: str, folder_id: str) -> bool:
    """
    Verifica si un archivo ya existe en la carpeta destino con reintentos.
    """
    # Escapar comillas simples en nombre por seguridad
    safe_name = nombre_archivo.replace("'", r"\'")
    query = f"name='{safe_name}' and '{folder_id}' in parents and trashed=false"

    for intento in range(MAX_RETRIES):
        try:
            results = service.files().list(
                q=query,
                spaces='drive',
                fields='files(id, name)',
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
                corpora="drive",
                driveId=SHARED_DRIVE_ID
            ).execute()

            return len(results.get('files', [])) > 0

        except HttpError as e:
            logger.warning(f"Error HTTP verificando existencia de '{nombre_archivo}' (Intento {intento+1}/{MAX_RETRIES}): {e}")
            if e.resp.status in [403, 429, 500, 502, 503, 504]:
                time.sleep(INITIAL_BACKOFF * (2 ** intento))
            else:
                break # Error no recuperable
                
        except Exception as e:
            logger.error(f"Error inesperado verificando archivo '{nombre_archivo}': {e}")
            break
            
    return False


def existe_multa_por_fecha_en_db(patente: str, fecha_timestamp: str) -> bool:
    """Verifica si ya existe una multa en la tabla multas_historico filtrando por patente y fecha."""
    if not fecha_timestamp:
        return False
    
    headers = {
        "apikey": CONFIG.SUPABASE_KEY,
        "Authorization": f"Bearer {CONFIG.SUPABASE_KEY}",
        "Content-Type": "application/json"
    }
    
    url = f"{CONFIG.SUPABASE_URL}/rest/v1/multas_historico"
    params = {
        "select": "id",
        "patente": f"eq.{patente}",
        "fecha_infraccion": f"eq.{fecha_timestamp}"
    }
    
    for intento in range(CONFIG.MAX_REINTENTOS):
        try:
            response = requests.get(url, headers=headers, params=params, timeout=10)
            if response.status_code == 200:
                return len(response.json()) > 0
            
            logger.warning(f"Error HTTP verificando multa por fecha en DB: {response.status_code}")
            
        except Exception as e:
            logger.warning(f"Error conexión DB verificando multa por fecha (Intento {intento+1}): {e}")
        
        if intento < CONFIG.MAX_REINTENTOS - 1:
            time.sleep(2)
            
    return False



def subir_archivo(service, ruta_archivo: str, folder_id: str) -> dict:
    """Sube un archivo a la carpeta del Shared Drive con reintentos."""
    nombre_archivo = os.path.basename(ruta_archivo)
    logger.info(f"Procesando archivo: {nombre_archivo}")

    # Verificar si ya existe
    if archivo_existe_en_drive(service, nombre_archivo, folder_id):
        logger.info(f"⏭ El archivo ya existe en Drive: {nombre_archivo}")
        return {"status": "existe", "name": nombre_archivo}

    file_metadata = {
        'name': nombre_archivo,
        'parents': [folder_id]
    }

    media = MediaFileUpload(
        ruta_archivo,
        mimetype='application/pdf',
        resumable=True
    )

    # Bucle de reintentos para la subida
    for intento in range(MAX_RETRIES):
        try:
            logger.info(f"Intentando subir '{nombre_archivo}' (Intento {intento+1}/{MAX_RETRIES})...")
            
            file = service.files().create(
                body=file_metadata,
                media_body=media,
                fields='id, name',
                supportsAllDrives=True
            ).execute()

            logger.info(f"✓ Subida exitosa: {nombre_archivo} (ID: {file.get('id')})")
            return {"status": "subido", "name": file.get('name'), "id": file.get('id')}

        except HttpError as e:
            logger.warning(f"Error HTTP al subir '{nombre_archivo}': {e}")
            # Errores temporales o de cuota
            if e.resp.status in [403, 429, 500, 502, 503, 504]:
                wait_time = INITIAL_BACKOFF * (2 ** intento)
                logger.info(f"Esperando {wait_time}s antes de reintentar...")
                time.sleep(wait_time)
            else:
                logger.error(f"Error no recuperable al subir '{nombre_archivo}': {e}")
                return {"status": "error", "name": nombre_archivo, "error": str(e)}

        except Exception as e:
            logger.error(f"Error inesperado al subir '{nombre_archivo}': {e}")
            # Si es un error de conexión, quizás valga la pena reintentar
            wait_time = INITIAL_BACKOFF * (2 ** intento)
            time.sleep(wait_time)

    logger.error(f"✗ Falló la subida de '{nombre_archivo}' después de {MAX_RETRIES} intentos.")
    return {"status": "error", "name": nombre_archivo, "error": "Max retries exceeded"}


def mover_archivo_local(ruta_origen: str, carpeta_destino: str):
    """Mueve un archivo a otra carpeta de forma segura con reintentos."""
    for intento in range(MAX_RETRIES):
        try:
            os.makedirs(carpeta_destino, exist_ok=True)
            nombre = os.path.basename(ruta_origen)
            ruta_destino = os.path.join(carpeta_destino, nombre)

            if os.path.exists(ruta_destino):
                base, ext = os.path.splitext(nombre)
                timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
                nombre = f"{base}_{timestamp}{ext}"
                ruta_destino = os.path.join(carpeta_destino, nombre)

            os.rename(ruta_origen, ruta_destino)
            logger.info(f"Archivo movido a: {carpeta_destino}")
            return
        
        except Exception as e:
            logger.error(f"Error al mover archivo local '{ruta_origen}' (Intento {intento+1}): {e}")
            if intento < MAX_RETRIES - 1:
                time.sleep(1)
    
    try:
        os.makedirs(carpeta_destino, exist_ok=True)
        nombre = os.path.basename(ruta_origen)
        ruta_destino = os.path.join(carpeta_destino, nombre)

        if os.path.exists(ruta_destino):
            base, ext = os.path.splitext(nombre)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            nombre = f"{base}_{timestamp}{ext}"
            ruta_destino = os.path.join(carpeta_destino, nombre)

        shutil.copy2(ruta_origen, ruta_destino)
        logger.info(f"Archivo copiado a: {carpeta_destino}")

        # for intento_delete in range(3):
        #     try:
        #         os.remove(ruta_origen)
        #         logger.info(f"Archivo original eliminado: {ruta_origen}")
        #         break
        #     except Exception as e_delete:
        #         if intento_delete < 2:
        #             time.sleep(1)
        #         else:
        #             logger.warning(f"No se pudo eliminar el archivo original '{ruta_origen}': {e_delete}")
    except Exception as e:
        logger.error(f"No se pudo mover ni copiar el archivo '{ruta_origen}': {e}")


def eliminar_o_mover_archivo(ruta_origen: str, carpeta_destino_fallback: str):
    """
    Intenta eliminar el archivo. Si falla (por estar en uso u otro error),
    lo mueve a la carpeta de respaldo (subidos).
    Antes de eliminar, intenta asegurar que no haya referencias sueltas.
    """
    import gc
    import subprocess
    
    # -------------------------------------------------------------------------
    # BLOQUE PARA CERRAR PROCESOS QUE PUEDAN BLOQUEAR EL ARCHIVO (CHROME)
    # COMENTAR ESTAS LÍNEAS SI NO SE DESEA CERRAR CHROME AUTOMÁTICAMENTE
    # -------------------------------------------------------------------------
    try:
        # logger.info("Cerrando instancias de Chrome/Chromedriver para liberar archivos...")
        subprocess.run(["taskkill", "/F", "/IM", "chrome.exe", "/T"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["taskkill", "/F", "/IM", "chromedriver.exe", "/T"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    # -------------------------------------------------------------------------
    
    # Intentar eliminar con reintentos
    for intento in range(3):
        try:
            # Forzar recolección de basura por si hay handles abiertos en Python
            gc.collect()
            
            if os.path.exists(ruta_origen):
                os.remove(ruta_origen)
                logger.info(f"Archivo eliminado correctamente: {ruta_origen}")
                return
            else:
                return # Ya no existe

        except Exception as e:
            # Si es el último intento, no insistir más con borrar
            if intento == 2:
                logger.warning(f"No se pudo eliminar '{ruta_origen}' tras 3 intentos: {e}")
            else:
                time.sleep(1)

    # Si llegamos aquí, falló la eliminación. Procedemos al fallback (mover).
    logger.info(f"Intentando mover a respaldo: {carpeta_destino_fallback}")
    mover_archivo_local(ruta_origen, carpeta_destino_fallback)


def subir_todos_los_pdfs(ruta_descargas: str, ruta_subidos: str):
    """Función principal."""
    logger.info("=" * 60)
    logger.info("INICIANDO PROCESO DE SUBIDA DE PDFS")
    logger.info("=" * 60)

    # Conectar
    service = conectar_drive()
    if not service:
        logger.critical("No se pudo establecer conexión. Abortando proceso.")
        return

    # Buscar PDFs
    patron = os.path.join(ruta_descargas, "*.pdf")
    archivos_pdf = glob.glob(patron)

    if not archivos_pdf:
        logger.info(f"No se encontraron archivos PDF en: {ruta_descargas}")
        return

    logger.info(f"Se encontraron {len(archivos_pdf)} archivos PDF para procesar.")

    # Estadísticas
    stats = {
        "subidos": 0,
        "existentes": 0,
        "errores": 0
    }

    for ruta_pdf in archivos_pdf:
        try:
            resultado = subir_archivo(service, ruta_pdf, FOLDER_ID_DRIVE)

            if resultado["status"] == "subido":
                stats["subidos"] += 1
                

            elif resultado["status"] == "existe":
                stats["existentes"] += 1
                

            else:
                stats["errores"] += 1
        
        except Exception as e:
            logger.error(f"Excepción no manejada procesando '{ruta_pdf}': {e}")
            stats["errores"] += 1

    # Resumen
    logger.info("=" * 60)
    logger.info("RESUMEN FINAL")
    logger.info(f"Subidos correctamente: {stats['subidos']}")
    logger.info(f"Ya existían: {stats['existentes']}")
    logger.info(f"Errores: {stats['errores']}")
    logger.info("=" * 60)

def inicializar_chromedriver():
    """Instala/obtiene el ChromeDriver una sola vez."""
    global CHROME_DRIVER_PATH
    
    if CHROME_DRIVER_PATH is not None:
        return CHROME_DRIVER_PATH
    
    if CHROME_DRIVER_LOCAL and os.path.exists(CHROME_DRIVER_LOCAL):
        logger.info(f"Usando ChromeDriver local: {CHROME_DRIVER_LOCAL}")
        CHROME_DRIVER_PATH = CHROME_DRIVER_LOCAL
        return CHROME_DRIVER_PATH
    
    logger.info("Inicializando ChromeDriver...")
    # Intentamos usar webdriver-manager si es posible, pero si falla o se cuelga, 
    # dejamos que Selenium lo maneje automáticamente (Selenium Manager)
    try:
        # Ponemos un timeout manual simulado (no real, pero informativo)
        logger.info("  Buscando driver compatible...")
        path_candidato = ChromeDriverManager().install()
        
        # Corrección: Asegurar que el path apunte al ejecutable chromedriver.exe
        # webdriver-manager a veces devuelve la ruta a un archivo de texto o al directorio raíz
        if path_candidato and not path_candidato.lower().endswith(".exe"):
            logger.info(f"  El path devuelto no es ejecutable ({path_candidato}). Buscando chromedriver.exe...")
            
            # Si es un archivo, tomar su directorio padre
            base_dir = os.path.dirname(path_candidato) if os.path.isfile(path_candidato) else path_candidato
            
            found_exe = None
            # Buscar chromedriver.exe recursivamente
            for root, dirs, files in os.walk(base_dir):
                for file in files:
                    if file.lower() == "chromedriver.exe":
                        found_exe = os.path.join(root, file)
                        break
                if found_exe:
                    break
            
            if found_exe:
                CHROME_DRIVER_PATH = found_exe
                logger.info(f"  ChromeDriver ejecutable encontrado: {CHROME_DRIVER_PATH}")
            else:
                logger.warning("  No se encontró chromedriver.exe en los archivos descargados. Se usará modo AUTO.")
                CHROME_DRIVER_PATH = "AUTO"
        else:
            CHROME_DRIVER_PATH = path_candidato

        logger.info(f"ChromeDriver listo: {CHROME_DRIVER_PATH}")
    except Exception as e:
        logger.warning(f"Nota: No se pudo usar webdriver-manager ({e}).")
        logger.info("Se intentará usar el gestor nativo de Selenium (Selenium Manager).")
        CHROME_DRIVER_PATH = "AUTO"
    
    return CHROME_DRIVER_PATH


# =============================================================================
# FUNCIONES DE LIMPIEZA
# =============================================================================
def limpiar_patente(patente: str) -> str:
    """
    Limpia la patente eliminando espacios, guiones y caracteres extraños.
    Solo conserva letras y números.
    """
    if not patente:
        return ""
    patente_limpia = re.sub(r'[^A-Za-z0-9]', '', patente)
    return patente_limpia.upper()


# =============================================================================
# FUNCIONES DE SUPABASE
# =============================================================================
def obtener_patentes() -> List[str]:
    """Obtiene todas las patentes de la tabla 'vehiculos'."""
    headers = {
        "apikey": CONFIG.SUPABASE_KEY,
        "Authorization": f"Bearer {CONFIG.SUPABASE_KEY}",
        "Content-Type": "application/json"
    }
    
    url = f"{CONFIG.SUPABASE_URL}/rest/v1/vehiculos"
    
    for intento in range(1, CONFIG.MAX_REINTENTOS + 1):
        logger.info(f"OBTENIENDO PATENTES - Intento {intento}/{CONFIG.MAX_REINTENTOS}")
        
        patentes = []
        offset = 0
        exito = True
        
        while True:
            params = {
                "select": "patente",
                "order": "patente.asc",
                "limit": 1000,
                "offset": offset
            }
            
            try:
                response = requests.get(url, headers=headers, params=params, timeout=30)
                
                if response.status_code != 200:
                    logger.error(f"Error HTTP obteniendo patentes: {response.status_code}")
                    exito = False
                    break
                
                registros = response.json()
                
                if not registros:
                    break
                
                for registro in registros:
                    patente = registro.get("patente")
                    if patente:
                        patente_limpia = limpiar_patente(patente)
                        if patente_limpia:
                            patentes.append(patente_limpia)
                
                logger.info(f"  Obtenidos {len(registros)} registros (total parcial: {len(patentes)})")
                
                if len(registros) < 1000:
                    break
                
                offset += 1000
                
            except Exception as e:
                logger.error(f"Error obteniendo patentes: {e}")
                exito = False
                break
        
        if exito and len(patentes) > 0:
            logger.info(f"Total patentes obtenidas: {len(patentes)}")
            return patentes
        
        if exito and len(patentes) == 0:
            logger.error("No se encontraron patentes en la base de datos")
            sys.exit(1)
        
        if intento < CONFIG.MAX_REINTENTOS:
            logger.info(f"Reintentando en {CONFIG.ESPERA_ENTRE_REINTENTOS} segundos...")
            time.sleep(CONFIG.ESPERA_ENTRE_REINTENTOS)
    
    logger.critical("No se pudieron obtener las patentes después de varios intentos.")
    mensaje_error_amigable = f" *Atención:* El robot de MULTAS - No se pudieron obtener las patentes después de varios intentos.\n\n📅 *Fecha y Hora:* {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}\n🛑"
    enviar_mensaje_slack(mensaje_error_amigable)
    sys.exit(1)


def existe_multa_en_db(patente: str, infraccion: str) -> bool:
    """Verifica si ya existe una multa en la tabla multas_historico con reintentos."""
    if not infraccion:
        return False
    
    headers = {
        "apikey": CONFIG.SUPABASE_KEY,
        "Authorization": f"Bearer {CONFIG.SUPABASE_KEY}",
        "Content-Type": "application/json"
    }
    
    url = f"{CONFIG.SUPABASE_URL}/rest/v1/multas_historico"
    params = {
        "select": "id",
        "patente": f"eq.{patente}",
        "infraccion": f"eq.{infraccion}"
    }
    
    for intento in range(CONFIG.MAX_REINTENTOS):
        try:
            response = requests.get(url, headers=headers, params=params, timeout=10)
            if response.status_code == 200:
                return len(response.json()) > 0
            
            logger.warning(f"Error HTTP verificando multa en DB: {response.status_code}")
            
        except Exception as e:
            logger.warning(f"Error conexión DB verificando multa (Intento {intento+1}): {e}")
        
        if intento < CONFIG.MAX_REINTENTOS - 1:
            time.sleep(2)
            
    return False


def convertir_importe_a_texto(importe_str: str) -> Optional[str]:
    """
    Limpia el importe pero lo mantiene como texto.
    La tabla tiene importe como TEXT, no como INT.
    """
    if not importe_str:
        return None
    return importe_str.strip()


def convertir_fecha_a_timestamp(fecha_str: str) -> Optional[str]:
    """
    Convierte fecha string a formato ISO para timestamp.
    Ejemplos:
        "2025-01-09 14:30" -> "2025-01-09T14:30:00"
        "09/01/2025 14:30" -> "2025-01-09T14:30:00"
        "09/01/2025" -> "2025-01-09T00:00:00"
    """
    if not fecha_str:
        return None
    
    fecha_str = fecha_str.strip()
    # Normalizar espacios para evitar errores con non-breaking spaces
    fecha_str = " ".join(fecha_str.split())
    
    # Grupos de formatos
    formatos_iso = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
    ]
    
    formatos_latam = [
        "%d/%m/%Y %H:%M",      # Prioridad alta: Formato PDF detalle
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y",
        "%d-%m-%Y %H:%M",      # Soporte para guiones (dd-mm-yyyy)
        "%d-%m-%Y",
    ]
    
    # Lógica inteligente: Si parece ISO (YYYY-...), probamos esos primero
    # Esto evita excepciones innecesarias en el depurador y es más eficiente
    usar_iso_primero = False
    if len(fecha_str) >= 4 and fecha_str[0:4].isdigit() and "-" in fecha_str:
        usar_iso_primero = True
        
    if usar_iso_primero:
        formatos = formatos_iso + formatos_latam
    else:
        formatos = formatos_latam + formatos_iso
    
    for formato in formatos:
        try:
            dt = datetime.strptime(fecha_str, formato)
            return dt.strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            continue
    
    return None


def diagnosticar_conexion_supabase() -> bool:
    """
    Ejecuta diagnósticos de conexión a Supabase.
    Retorna True si INSERT funciona, False si no.
    """
    headers = {
        "apikey": CONFIG.SUPABASE_KEY,
        "Authorization": f"Bearer {CONFIG.SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation"
    }
    
    logger.info("=" * 60)
    logger.info("DIAGNÓSTICO DE CONEXIÓN A SUPABASE")
    logger.info("=" * 60)
    
    for intento in range(1, 4):
        if intento > 1:
            logger.info(f"Reintentando diagnóstico (Intento {intento})...")
            
        try:
            # Test 1: SELECT en vehiculos
            logger.info("[1/2] SELECT en tabla 'vehiculos'...")
            response = requests.get(
                f"{CONFIG.SUPABASE_URL}/rest/v1/vehiculos",
                headers=headers,
                params={"select": "patente", "limit": 1},
                timeout=10
            )
            logger.info(f"      Status: {response.status_code}")
            if response.status_code == 200:
                data = response.json()
                logger.info(f"      ✓ OK - {len(data)} registro(s)")
            else:
                logger.error(f"      ✗ Error: {response.text[:100]}")
                raise Exception(f"SELECT falló con status {response.status_code}")

            # Test 2: INSERT en multas_historico
            logger.info("[2/2] INSERT de prueba en 'multas_historico'...")
            
            registro_prueba = {"patente": "ZZZTEST", "infraccion": "TEST_BORRAR", "lugar": "TEST"}
            
            response = requests.post(
                f"{CONFIG.SUPABASE_URL}/rest/v1/multas_historico",
                headers=headers,
                json=registro_prueba,
                timeout=10
            )
            logger.info(f"      Status: {response.status_code}")
            
            if response.status_code in [200, 201]:
                logger.info("      ✓✓✓ INSERT OK ✓✓✓")
                # Eliminar registro de prueba
                try:
                    data = response.json()
                    if data and len(data) > 0:
                        id_prueba = data[0].get("id")
                        if id_prueba:
                            requests.delete(
                                f"{CONFIG.SUPABASE_URL}/rest/v1/multas_historico",
                                headers=headers,
                                params={"id": f"eq.{id_prueba}"},
                                timeout=10
                            )
                            logger.info("      (Registro de prueba eliminado)")
                except Exception:
                    pass
                logger.info("=" * 60)
                return True
            else:
                logger.error("      ✗✗✗ INSERT FALLÓ ✗✗✗")
                logger.error(f"      Response: {response.text[:200]}")
                raise Exception(f"INSERT falló con status {response.status_code}")
                
        except Exception as e:
            logger.error(f"      ✗ Error diagnóstico intento {intento}: {e}")
            if intento < 3:
                time.sleep(2)
    
    logger.info("=" * 60)
    return False


def insertar_multas_en_db(multas: List[dict]) -> Tuple[int, int]:
    """
    Inserta las multas en la tabla multas_historico de Supabase.
    
    Args:
        multas: Lista de diccionarios con los datos de las multas
    
    Returns:
        Tuple: (insertados, errores)
    """
    if not multas:
        return (0, 0)
    
    headers = {
        "apikey": CONFIG.SUPABASE_KEY,
        "Authorization": f"Bearer {CONFIG.SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=representation"
    }
    
    url = f"{CONFIG.SUPABASE_URL}/rest/v1/multas_historico"
    
    insertados = 0
    errores = 0
    
    for idx, multa in enumerate(multas, 1):
        logger.info(f"  [{idx}/{len(multas)}] Insertando: {multa.get('infraccion')}")
        
        registro = {
            "patente": multa.get("patente") or None,
            "infraccion": multa.get("infraccion") or None,
            "fecha_infraccion": convertir_fecha_a_timestamp(multa.get("fecha_infraccion", "")),
            "importe": convertir_importe_a_texto(multa.get("importe", "")),
            "lugar": multa.get("lugar") or None,
            "lugar_detalle": multa.get("lugar_detalle") or None,
            "detalle": multa.get("detalle") or None,
            "fecha_anotacion": convertir_fecha_a_timestamp(multa.get("fecha_anotacion", "")),
            "conductor_responsable": multa.get("conductor_responsable") or None,
            "observaciones": multa.get("observaciones") or None,
            "ibutton": multa.get("ibutton") or None,
            "origen_actualizacion": "carga_automatica"
        }
        
        # Eliminar campos con None
        registro_limpio = {k: v for k, v in registro.items() if v is not None}
        
        exito_insercion = False
        
        # Reintentos de inserción
        for intento in range(CONFIG.MAX_REINTENTOS):
            try:
                response = requests.post(url, headers=headers, json=registro_limpio, timeout=15)
                
                if response.status_code in [200, 201]:
                    insertados += 1
                    logger.info(f"      ✓ OK")
                    exito_insercion = True
                    break
                else:
                    logger.warning(f"      ✗ Error {response.status_code} (Intento {intento+1}): {response.text[:150]}")
                    
            except requests.exceptions.Timeout:
                logger.warning(f"      ✗ Timeout (Intento {intento+1})")
                
            except requests.exceptions.ConnectionError as e:
                logger.warning(f"      ✗ Error conexión (Intento {intento+1}): {e}")
                
            except Exception as e:
                logger.warning(f"      ✗ {type(e).__name__} (Intento {intento+1}): {e}")
            
            if intento < CONFIG.MAX_REINTENTOS - 1:
                time.sleep(2)
        
        if not exito_insercion:
            errores += 1
            logger.error(f"      ✗ FALLO DEFINITIVO al insertar multa {multa.get('infraccion')}")
    
    return (insertados, errores)


# =============================================================================
# CLASE ANTI-CAPTCHA
# =============================================================================
class AntiCaptchaSolver:
    """Resuelve reCAPTCHA v2 usando anti-captcha.com"""

    BASE_URL = "https://api.anti-captcha.com"

    def __init__(self, api_key: str):
        self.api_key = api_key

    def get_balance(self) -> float:
        try:
            response = requests.post(
                f"{self.BASE_URL}/getBalance",
                json={"clientKey": self.api_key},
                timeout=30,
            )
            result = response.json()
            if result.get("errorId") != 0:
                raise Exception(f"Error: {result.get('errorDescription')}")
            return result.get("balance", 0.0)
        except Exception as e:
            logger.error(f"Error obteniendo balance AntiCaptcha: {e}")
            raise

    def solve_recaptcha_v2(self, website_url: str, website_key: str, timeout: int = 180) -> str:
        log("Resolviendo captcha...")

        try:
            create_response = requests.post(
                f"{self.BASE_URL}/createTask",
                json={
                    "clientKey": self.api_key,
                    "task": {
                        "type": "RecaptchaV2TaskProxyless",
                        "websiteURL": website_url,
                        "websiteKey": website_key,
                    },
                },
                timeout=30,
            )
            create_result = create_response.json()

            if create_result.get("errorId") != 0:
                raise Exception(f"Error creando tarea: {create_result.get('errorDescription')}")

            task_id = create_result.get("taskId")

            start_time = time.time()
            while time.time() - start_time < timeout:
                time.sleep(5)

                try:
                    result_response = requests.post(
                        f"{self.BASE_URL}/getTaskResult",
                        json={"clientKey": self.api_key, "taskId": task_id},
                        timeout=30,
                    )
                    result = result_response.json()

                    if result.get("errorId") != 0:
                        raise Exception(f"Error: {result.get('errorDescription')}")

                    if result.get("status") == "ready":
                        log("Captcha resuelto OK")
                        return result.get("solution", {}).get("gRecaptchaResponse")

                    # No logear cada poll, muy verboso
                except Exception as e:
                    logger.warning(f"  Error consultando estado tarea (reintentando): {e}")

            raise Exception("Timeout esperando solución del captcha")
            
        except Exception as e:
            logger.error(f"Error resolviendo captcha: {e}")
            raise


# =============================================================================
# FUNCIONES COMUNES
# =============================================================================
def get_recaptcha_sitekey(driver) -> str:
    """Extrae el sitekey del reCAPTCHA de la página."""
    try:
        recaptcha_div = driver.find_element(By.CLASS_NAME, "g-recaptcha")
        sitekey = recaptcha_div.get_attribute("data-sitekey")
        if sitekey:
            return sitekey
    except Exception:
        pass

    try:
        iframe = driver.find_element(By.XPATH, "//iframe[contains(@src, 'recaptcha')]")
        src = iframe.get_attribute("src")
        match = re.search(r"k=([^&]+)", src)
        if match:
            return match.group(1)
    except Exception:
        pass

    try:
        match = re.search(r'data-sitekey="([^"]+)"', driver.page_source)
        if match:
            return match.group(1)
    except Exception:
        pass

    raise Exception("No se pudo encontrar el sitekey del reCAPTCHA")


def inject_recaptcha_token(driver, token: str):
    """Inyecta el token de reCAPTCHA en la página."""
    driver.switch_to.default_content()

    script = """
    (function(token) {
        var textareas = document.querySelectorAll('textarea[name="g-recaptcha-response"], #g-recaptcha-response');
        textareas.forEach(function(ta) {
            ta.style.display = 'block';
            ta.value = token;
            ta.innerHTML = token;
        });

        if (textareas.length === 0) {
            var div = document.querySelector('.g-recaptcha');
            if (div) {
                var ta = document.createElement('textarea');
                ta.id = 'g-recaptcha-response';
                ta.name = 'g-recaptcha-response';
                ta.value = token;
                ta.style.display = 'none';
                div.appendChild(ta);
            }
        }

        var div = document.querySelector('.g-recaptcha');
        if (div) {
            var cb = div.getAttribute('data-callback');
            if (cb && typeof window[cb] === 'function') {
                window[cb](token);
            }
        }

        if (typeof ___grecaptcha_cfg !== 'undefined' && ___grecaptcha_cfg.clients) {
            Object.keys(___grecaptcha_cfg.clients).forEach(function(key) {
                var client = ___grecaptcha_cfg.clients[key];
                if (client) {
                    Object.keys(client).forEach(function(prop) {
                        if (client[prop] && typeof client[prop] === 'object') {
                            if (typeof client[prop].callback === 'function') {
                                client[prop].callback(token);
                            }
                            Object.keys(client[prop]).forEach(function(sub) {
                                if (client[prop][sub] && typeof client[prop][sub].callback === 'function') {
                                    client[prop][sub].callback(token);
                                }
                            });
                        }
                    });
                }
            });
        }
    })(arguments[0]);
    """
    driver.execute_script(script, token)


def crear_driver(download_path: str, max_reintentos: int = 3) -> webdriver.Chrome:
    """Crea una nueva instancia del navegador Chrome con reintentos."""
    options = webdriver.ChromeOptions()
<<<<<<< HEAD
    options.add_argument("--start-maximized")
    
    # Detectar Sistema Operativo
    sistema_operativo = platform.system()
    logger.info(f"Sistema Operativo detectado: {sistema_operativo}")

    # Configuración específica para Linux (Docker/Servidores)
    if sistema_operativo == "Linux":
        logger.info("Aplicando parches de compatibilidad para Linux...")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-gpu")
        options.add_argument("--disable-extensions")
        options.add_argument("--remote-debugging-port=9222")

    # Modo headless para ejecución sin display (SSH/cronjob)
    if env_bool("HEADLESS", False):
        logger.info("Modo HEADLESS activado")
        options.add_argument("--headless=new")
        options.add_argument("--window-size=1920,1080")
        
        # En Windows Headless a veces ayuda desactivar GPU también
        if sistema_operativo == "Windows":
             options.add_argument("--disable-gpu")
=======
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--disable-software-rasterizer")
    options.add_argument("--disable-extensions")
    options.add_argument("--remote-debugging-port=0")  # Puerto aleatorio por instancia

    # Modo headless para ejecución sin display (SSH/cronjob)
    if env_bool("HEADLESS", False):
        options.add_argument("--headless=new")
        options.add_argument("--window-size=1920,1080")
    else:
        options.add_argument("--start-maximized")
>>>>>>> a4a671e22704cf782d791cdafb3cf3ba33fc01a0

    prefs = {
        "download.default_directory": download_path,
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "plugins.always_open_pdf_externally": True,
        "safebrowsing.enabled": True
    }
    options.add_experimental_option("prefs", prefs)

<<<<<<< HEAD
    try:
        if CHROME_DRIVER_PATH == "AUTO":
            driver = webdriver.Chrome(options=options)
        else:
            driver = webdriver.Chrome(
                service=Service(CHROME_DRIVER_PATH),
                options=options
            )
        return driver
    except Exception as e:
        logger.error(f"Error fatal creando driver: {e}")
        logger.info("Intentando fallback forzando modo headless y opciones agresivas...")
        
        # Último intento con opciones máximas de compatibilidad
        options.add_argument("--headless=new")
        options.add_argument("--window-size=1920,1080")
        options.add_argument("--ignore-certificate-errors")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        
        if CHROME_DRIVER_PATH == "AUTO":
            return webdriver.Chrome(options=options)
        else:
            return webdriver.Chrome(
                service=Service(CHROME_DRIVER_PATH),
                options=options
            )
=======
    for intento in range(max_reintentos):
        try:
            if CHROME_DRIVER_PATH == "AUTO":
                driver = webdriver.Chrome(options=options)
            else:
                driver = webdriver.Chrome(
                    service=Service(CHROME_DRIVER_PATH),
                    options=options
                )
            return driver
        except Exception as e:
            if intento < max_reintentos - 1:
                log(f"Error creando Chrome (intento {intento + 1}/{max_reintentos})", "warning")
                time.sleep(3)
            else:
                raise
>>>>>>> a4a671e22704cf782d791cdafb3cf3ba33fc01a0


def cerrar_driver(driver: webdriver.Chrome):
    """Cierra el navegador de forma segura."""
    try:
        driver.quit()
    except Exception:
        pass


def esperar_descarga_caba(download_path: str, archivos_pdf_antes: set, timeout: int = 20) -> Tuple[Optional[str], bool]:
    """
    Espera a que se complete una descarga de CABA.
    
    Args:
        download_path: Ruta de descargas
        archivos_pdf_antes: Set de archivos PDF antes del click
        timeout: Tiempo máximo de espera
    
    Returns:
        Tuple: (ruta_archivo, exito)
    """
    tiempo_inicio = time.time()
    
    while time.time() - tiempo_inicio < timeout:
        time.sleep(0.5)
        
        # Verificar descargas en progreso
        archivos_temp = glob.glob(os.path.join(download_path, "*.crdownload"))
        
        # Obtener PDFs actuales
        archivos_pdf_despues = set(glob.glob(os.path.join(download_path, "*.pdf")))
        pdfs_nuevos = archivos_pdf_despues - archivos_pdf_antes
        
        if pdfs_nuevos and not archivos_temp:
            archivo_nuevo = max(pdfs_nuevos, key=os.path.getmtime)
            time.sleep(0.5)
            
            try:
                tamanio = os.path.getsize(archivo_nuevo)
                if tamanio > 1024:
                    return (archivo_nuevo, True)
                else:
                    logger.warning(f"    Archivo muy pequeño ({tamanio} bytes)")
                    return (None, False)
            except Exception:
                pass
        
        if archivos_temp:
            continue
        
        if time.time() - tiempo_inicio > 8 and not pdfs_nuevos:
            return (None, False)
    
    return (None, False)


def crear_registro_vacio(patente: str, lugar: str, fecha_anotacion: str) -> dict:
    """Crea un registro vacío con la estructura estándar."""
    return {
        "infraccion": "",
        "patente": patente,
        "fecha_infraccion": "",
        "vencimiento": "",
        "importe": "",
        "estado_cupon": "",
        "estado_causa": "",
        "lugar": lugar,
        "lugar_detalle": "",
        "detalle": "",
        "fecha_anotacion": fecha_anotacion,
        "conductor_responsable": "",
        "observaciones": ""
    }


# =============================================================================
# FUNCIONES ESPECÍFICAS CABA
# =============================================================================
def renombrar_archivo_caba(ruta_original: str, patente: str, infraccion: str, ruta_destino: str) -> str:
    """Renombra el archivo descargado con el formato patente_infraccion_CABA."""
    if not ruta_original or not os.path.exists(ruta_original):
        return None
    
    _, extension = os.path.splitext(ruta_original)
    nuevo_nombre = f"{patente}_{infraccion}_CABA{extension}"
    nueva_ruta = os.path.join(ruta_destino, nuevo_nombre)
    
    if os.path.exists(nueva_ruta):
        timestamp = datetime.now().strftime("%H%M%S")
        nuevo_nombre = f"{patente}_{infraccion}_CABA_{timestamp}{extension}"
        nueva_ruta = os.path.join(ruta_destino, nuevo_nombre)
    
    try:
        os.rename(ruta_original, nueva_ruta)
        logger.info(f"    Archivo guardado: {nuevo_nombre}")
        return nueva_ruta
    except Exception as e:
        logger.error(f"    Error renombrando archivo: {e}")
        return ruta_original


def consultar_multas_caba(patente: str, solver: AntiCaptchaSolver, driver: webdriver.Chrome, wait: WebDriverWait,ruta_descargas: str) -> List[dict]:
    """Consulta multas en CABA para una patente específica (usa driver existente)."""
    
    fecha_anotacion = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    
    MAX_REINTENTOS_CABA = 3
    
    for intento in range(1, MAX_REINTENTOS_CABA + 1):
        coleccion_multas = []
        try:
            logger.info(f"Ingresando a CABA (Intento {intento})...")
            driver.get(CONFIG.URL_CABA)
            time.sleep(3)

            # Seleccionar Radio Button "Una patente"
            try:
                radio_patente = wait.until(
                    EC.element_to_be_clickable((By.XPATH, "//label[contains(text(), 'Una patente')]"))
                )
                radio_patente.click()
            except Exception:
                radio_input = driver.find_element(
                    By.XPATH,
                    "//input[@type='radio' and following-sibling::label[contains(text(),'Una patente')]]"
                )
                driver.execute_script("arguments[0].click();", radio_input)
            time.sleep(2)

            # Ingresar el Dominio
            input_dominio = wait.until(EC.element_to_be_clickable((By.ID, "edit-dominio")))
            input_dominio.click()
            input_dominio.clear()
            input_dominio.send_keys(patente)

            # Resolver reCAPTCHA
            time.sleep(2)
            sitekey = get_recaptcha_sitekey(driver)
            token = solver.solve_recaptcha_v2(website_url=CONFIG.URL_CABA, website_key=sitekey)
            inject_recaptcha_token(driver, token)
            time.sleep(2)

            # Clic en "Consultar"
            boton_consultar = wait.until(
                EC.element_to_be_clickable((By.XPATH, "//button[contains(text(), 'Consultar')]"))
            )
            boton_consultar.click()
            time.sleep(5)

            # Verificar si aparece mensaje "No registrás infracciones"
            try:
                msg_sin_infracciones = driver.find_element(
                    By.XPATH, 
                    "//*[contains(text(), 'No registrás infracciones en este momento')]"
                )
                if msg_sin_infracciones.is_displayed():
                    logger.info("CABA: No registra infracciones - Saltando...")
                    mensaje_error_amigable = f" *Atención:* El robot de MULTAS - CABA: No registra infracciones - Saltando....\n\n📅 *Fecha y Hora:* {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}\n🛑"
                    enviar_mensaje_slack(mensaje_error_amigable)
                    return coleccion_multas
            except Exception:
                pass

            # Extracción de datos
            try:
                contenedor_acordeon = wait.until(
                    EC.presence_of_element_located((By.ID, "accordionExample"))
                )
                cards = contenedor_acordeon.find_elements(By.CLASS_NAME, "card")
                logger.info(f"CABA: {len(cards)} infracciones encontradas")

                for index, card in enumerate(cards):
                    registro = crear_registro_vacio(patente, "CABA", fecha_anotacion)
                    datos_completos = False
                    header_card = None
                    
                    # Bucle de reintentos para obtener datos completos (hasta 3 veces)
                    for intento_card in range(3):
                        try:
                            # --- 1. Extraer datos visibles (Header) ---
                            try:
                                label_elem = card.find_element(By.CLASS_NAME, "collapse-label")
                                label_text = label_elem.text.strip()
                                
                                # Parsear label
                                match = re.search(r"Acta N°(.*?) - (\d{4}-\d{2}-\d{2}) (\d{2}:\d{2})", label_text)
                                if match:
                                    registro["infraccion"] = match.group(1).strip()
                                    registro["fecha_infraccion"] = f"{match.group(2)} {match.group(3)}"
                            except Exception:
                                pass

                            # Verificar en DB (solo si tenemos infracción y es el primer intento efectivo)
                            if registro["infraccion"] and intento_card == 0:
                                if existe_multa_en_db(patente, registro["infraccion"]):
                                    registro = None # Marcar para no procesar
                                    datos_completos = True
                                    break

                                # Verificar también por fecha (para evitar duplicados si cambia el ID pero es la misma infracción)
                                if registro["fecha_infraccion"]:
                                    ts_fecha = convertir_fecha_a_timestamp(registro["fecha_infraccion"])
                                    if ts_fecha and existe_multa_por_fecha_en_db(patente, ts_fecha):
                                        registro = None
                                        datos_completos = True
                                        break

                            try:
                                registro["detalle"] = card.find_element(By.CLASS_NAME, "collapse-title").text.strip()
                            except Exception:
                                pass

                            try:
                                # Lógica prioritaria para importes con descuento (Clases .without-crossing-out)
                                try:
                                    # Intentamos buscar el importe "sin tachar" (el vigente)
                                    # Se busca específicamente dentro de la clase que indica que NO está tachado
                                    importe_elem = card.find_element(By.CSS_SELECTOR, ".without-crossing-out strong")
                                    registro["importe"] = importe_elem.text.strip()
                                except Exception:
                                    # Fallback 1: Buscar por clase legacy collapse-subtitle
                                    try:
                                        registro["importe"] = card.find_element(By.CLASS_NAME, "collapse-subtitle").text.strip()
                                    except Exception:
                                        # Fallback 2: Buscar por contenedor genérico cost-and-discount
                                        try:
                                            # Si llegamos aquí, tomamos el texto completo.
                                            # Si hubiera tachado y no lo detectamos antes, esto podría traer ambos,
                                            # pero es el último recurso.
                                            registro["importe"] = card.find_element(By.CLASS_NAME, "cost-and-discount").text.strip()
                                        except Exception:
                                            pass
                            except Exception:
                                pass

                            # CORRECCIÓN: Buscar la frase en TODO el texto visible de la tarjeta, no solo en el subtítulo
                            try:
                                texto_card = card.text.lower()
                                if "resolver" in texto_card and "controlador" in texto_card:
                                    registro["importe"] = "$0.00"
                                    registro["observaciones"] = "Se debe resolver con un controlador"
                            except Exception:
                                pass

                            # --- 2. Expandir y extraer datos ocultos ---
                            try:
                                header_card = card.find_element(By.CSS_SELECTOR, ".card-header, button[data-bs-toggle='collapse'], .accordion-button")
                                
                                # Verificar si está expandido
                                is_expanded = header_card.get_attribute("aria-expanded")
                                if is_expanded != "true":
                                    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", header_card)
                                    time.sleep(0.5)
                                    header_card.click()
                                    time.sleep(1.5)
                                
                                # Extraer lugar_detalle
                                card_body = card.find_element(By.CSS_SELECTOR, ".collapse.show .card-body, .card-body")
                                body_text = card_body.text
                                
                                lugar_texto = ""
                                try:
                                    lugar_elemento = card_body.find_element(By.XPATH, ".//h5[contains(text(), 'Lugar')]/following-sibling::span")
                                    lugar_texto = lugar_elemento.text.strip()
                                except Exception:
                                    pass
                                
                                estado_acta_texto = ""
                                match_estado = re.search(r"Estado del acta:\s*(.+?)(?=Legajo:|Controlador:|$)", body_text, re.DOTALL)
                                if match_estado:
                                    estado_acta_texto = match_estado.group(1).strip()
                                
                                partes = []
                                if lugar_texto:
                                    partes.append(f"Lugar: {lugar_texto}")
                                if estado_acta_texto:
                                    partes.append(f"Estado: {estado_acta_texto}")
                                registro["lugar_detalle"] = " | ".join(partes)
                                
                                # --- Lógica para "Resolver con controlador" ---
                                # Si se detecta que debe resolverse con controlador, se asignan valores por defecto
                                if "resolver" in body_text.lower() and "controlador" in body_text.lower():
                                    registro["importe"] = "$0.00"
                                    registro["observaciones"] = "Se debe resolver con un controlador"
                                
                            except Exception:
                                pass

                            # --- 3. Validar completitud ---
                            if (registro["infraccion"] and registro["importe"] and 
                                registro["detalle"] and registro["lugar_detalle"]):
                                datos_completos = True
                                break # Éxito, salir del loop de intentos
                            else:
                                # Faltan datos, esperar y reintentar
                                faltantes = []
                                if not registro["infraccion"]: faltantes.append("infraccion")
                                if not registro["importe"]: faltantes.append("importe")
                                if not registro["detalle"]: faltantes.append("detalle")
                                if not registro["lugar_detalle"]: faltantes.append("lugar_detalle")
                                
                                logger.warning(f"    Card {index + 1} (Intento {intento_card+1}/3): Faltan datos ({', '.join(faltantes)}). Reintentando...")
                                time.sleep(2)
                                
                        except Exception as e:
                            logger.error(f"    Card {index + 1} (Intento {intento_card+1}/3): Error parcial {e}. Reintentando...")
                            time.sleep(2)
                    
                    # Si registro es None, es porque ya existía en DB
                    if registro is None:
                        time.sleep(1)
                        continue
                        
                    # Si terminaron los intentos y faltan datos
                    if not datos_completos:
                        logger.warning(f"    Card {index + 1}: ADVERTENCIA - Se procede con datos incompletos tras 3 intentos.")
                        

                    # Descargar foto (siempre intentamos, aunque falten datos)
                    try:
                        if header_card: # Asegurar que tenemos referencia al header
                            # Asegurar que esté visible/expandido para ver el botón
                            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", header_card)
                        
                        btn_descargar = card.find_element(
                            By.XPATH, 
                            ".//button[contains(text(), 'Descargar Foto')] | .//a[contains(text(), 'Descargar Foto')]"
                        )
                        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", btn_descargar)
                        time.sleep(0.5)
                        
                        # Guardar lista de archivos ANTES del click
                        archivos_antes_click = set(glob.glob(os.path.join(ruta_descargas, "*.pdf")))

                        btn_descargar.click()

                        # Esperar y verificar descarga (pasando archivos_antes_click)
                        archivo_descargado, descarga_exitosa = esperar_descarga_caba(
                            ruta_descargas,
                            archivos_antes_click,
                            timeout=20
                        )

                        if descarga_exitosa and archivo_descargado:
                            renombrar_archivo_caba(archivo_descargado, patente, registro["infraccion"], ruta_descargas)
                            logger.info(f"CABA: {len(cards)} descarga Correcta ")
                        else:
                            logger.warning(f"    Card {index + 1}: Error de descarga - Continuando sin foto")
                            registro["observaciones"] = "Error al descargar foto"
                            
                    except Exception as e:
                        logger.error(f"    Card {index + 1}: No se pudo descargar foto - {str(e)[:50]}")
                        
                    
                    # Cerrar card
                    try:
                        if header_card:
                            is_expanded = header_card.get_attribute("aria-expanded")
                            if is_expanded == "true":
                                header_card.click()
                                time.sleep(0.5)
                    except Exception:
                        pass
                        
                    if registro["infraccion"]:
                        coleccion_multas.append(registro)

            except Exception as e:
                # Verificar si es el mensaje de sin infracciones
                try:
                    msg = driver.find_element(By.TAG_NAME, "body").text
                    if "No registra infracciones" in msg or "No registrás infracciones" in msg:
                        logger.info("CABA: No hay infracciones para este dominio")
                    else:
                        logger.error(f"CABA: Error - {e}")
                        
                        raise # Re-lanzar para el loop externo
                except Exception:
                    logger.error(f"CABA: Error - {e}")
                    raise # Re-lanzar para el loop externo

            # Si llegamos aquí sin excepciones mayores, retornamos lo encontrado
            return coleccion_multas

        except Exception as e:
            logger.error(f"CABA: Error intento {intento} - {e}")
            if intento < MAX_REINTENTOS_CABA:
                time.sleep(3)

    return []


# =============================================================================
# FUNCIONES ESPECÍFICAS BUENOS AIRES
# =============================================================================
def obtener_ultimo_pdf(download_path: str) -> str:
    """Obtiene el PDF más reciente en la carpeta de descargas."""
    patron = os.path.join(download_path, "*.pdf")
    archivos_pdf = glob.glob(patron)
    
    if not archivos_pdf:
        return None
    
    archivos_pdf.sort(key=os.path.getmtime, reverse=True)
    return archivos_pdf[0]


def extraer_datos_pdf(ruta_pdf: str) -> dict:
    """Extrae Fecha, Hora y Lugar del PDF de infracción BA."""
    datos = {"fecha": "", "hora": "", "lugar": ""}
    
    try:
        with pdfplumber.open(ruta_pdf) as pdf:
            page = pdf.pages[0]
            text = page.extract_text()
            
            if not text:
                return datos
            
            match_fecha = re.search(r"Fecha:\s+(\d{2}/\d{2}/\d{4})", text)
            if match_fecha:
                datos["fecha"] = match_fecha.group(1)
            
            match_hora = re.search(r"Hora:\s+(\d{2}:\d{2})", text)
            if match_hora:
                datos["hora"] = match_hora.group(1)
            
            match_lugar = re.search(r"en:\s+(.*?),\s+conduciendo", text, re.IGNORECASE)
            if match_lugar:
                datos["lugar"] = match_lugar.group(1).strip()
            else:
                match_lugar_alt = re.search(r"en:\s+(.+?)(?:\n|$)", text)
                if match_lugar_alt:
                    datos["lugar"] = match_lugar_alt.group(1).strip()
            
            # --- Soporte para formato "Imprimir Detalle" ---
            if not datos["fecha"] or not datos["hora"]:
                # Busca "Fecha y Hora: dd/mm/yyyy HH:MM"
                match_fecha_hora = re.search(r"Fecha y Hora:\s+(\d{2}/\d{2}/\d{4})\s+(\d{2}:\d{2})", text)
                if match_fecha_hora:
                    datos["fecha"] = match_fecha_hora.group(1)
                    datos["hora"] = match_fecha_hora.group(2)
            
            if not datos["lugar"]:
                # Busca "Lugar de la Infracción: ..."
                match_lugar_detalle = re.search(r"Lugar de la Infracción:\s+(.+?)(?:\n|$)", text)
                if match_lugar_detalle:
                     datos["lugar"] = match_lugar_detalle.group(1).strip()
    
    except Exception as e:
        logger.error(f"    Error leyendo PDF: {e}")
    
    return datos


def renombrar_pdf_ba(ruta_original: str, download_path: str, patente: str, infraccion: str) -> str:
    """Renombra el PDF descargado a formato patente_infraccion_BA.pdf"""
    infraccion_limpia = infraccion.replace("/", "-").replace("\\", "-")
    nuevo_nombre = f"{patente}_{infraccion_limpia}_BA.pdf"
    nueva_ruta = os.path.join(download_path, nuevo_nombre)
    
    if os.path.exists(nueva_ruta):
        try:
            os.remove(nueva_ruta)
        except OSError:
            pass
    
    try:
        os.rename(ruta_original, nueva_ruta)
        return nueva_ruta
    except OSError as e:
        logger.error(f"Error al renombrar PDF BA: {e}")
        return ruta_original


def extraer_datos_pagina_ba(driver, wait, patente: str, fecha_anotacion: str, download_path: str) -> List[dict]:
    """Extrae los datos de los paneles visibles en la página actual de BA."""
    try:
        wait.until(EC.presence_of_element_located((By.ID, "accordion")))
    except Exception:
        pass

    try:
        panels = wait.until(EC.presence_of_all_elements_located(
            (By.CSS_SELECTOR, "#accordion .panel.panel-default")
        ))
    except Exception:
        panels = driver.find_elements(By.CSS_SELECTOR, "#accordion .panel.panel-default")

    datos_pagina = []

    for idx, panel in enumerate(panels, 1):
        registro = crear_registro_vacio(patente, "Provincia de Buenos Aires", fecha_anotacion)
        datos_completos = False
        
        # Bucle de reintentos por panel
        for intento in range(3):
            try:
                # Extraer N° de Acta
                try:
                    strong_elem = panel.find_element(By.CSS_SELECTOR, "strong.no-break")
                    registro["infraccion"] = strong_elem.text.strip()
                except Exception:
                    pass

                # Verificar en DB (solo primer intento)
                if registro["infraccion"] and intento == 0:
                    if existe_multa_en_db(patente, registro["infraccion"]):
                        logger.info(f"    Panel {idx}: {registro['infraccion']} - YA EXISTE - Saltando")
                        registro = None
                        datos_completos = True
                        break
                    logger.info(f"    Panel {idx}: {registro['infraccion']} - Procesando...")

                # Extraer campos del texto visible
                texto = panel.text
                for line in texto.splitlines():
                    line = line.strip()
                    if not line or ":" not in line:
                        continue
                    key, value = line.split(":", 1)
                    key = key.strip()
                    value = value.strip()
                    if key == "Generación":
                        registro["fecha_infraccion"] = value
                    elif key == "Vencimiento":
                        registro["vencimiento"] = value
                    elif key == "Importe":
                        registro["importe"] = value

                # Verificar también por fecha (para evitar duplicados si cambia el ID pero es la misma infracción)
                if registro["fecha_infraccion"]:
                    ts_fecha = convertir_fecha_a_timestamp(registro["fecha_infraccion"])
                    if ts_fecha and existe_multa_por_fecha_en_db(patente, ts_fecha):
                        logger.info(f"    Panel {idx}: Fecha {ts_fecha} - YA EXISTE EN DB - Saltando")
                        registro = None
                        datos_completos = True
                        break

                # Estado CUPÓN y CAUSA
                try:
                    elem = panel.find_element(By.XPATH, ".//*[contains(text(), 'Estado CUPÓN')]/following::*[1]")
                    registro["estado_cupon"] = elem.text.strip()
                except Exception:
                    pass

                try:
                    elem = panel.find_element(By.XPATH, ".//*[contains(text(), 'Estado CAUSA')]/following::*[1]")
                    registro["estado_causa"] = elem.text.strip()
                except Exception:
                    pass

                # Expandir panel y extraer detalle
                try:
                    boton_expandir = panel.find_element(By.CSS_SELECTOR, "a.expand, a[data-toggle='collapse'], .panel-heading a")
                    
                    # Verificar si ya está expandido (a veces lo están)
                    # En BA, el atributo aria-expanded suele estar en el link
                    is_expanded = boton_expandir.get_attribute("aria-expanded")
                    
                    if is_expanded != "true":
                        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", boton_expandir)
                        time.sleep(0.5)
                        boton_expandir.click()
                        time.sleep(1.5)
                    else:
                        logger.info(f"    Panel {idx}: Ya estaba expandido. Procediendo a extracción.")
                        time.sleep(0.5) # Pequeña pausa para asegurar estabilidad del DOM
                    
                    # Extraer detalle
                    try:
                        # Intentamos buscar en el panel colapsable visible
                        elem = panel.find_element(By.CSS_SELECTOR, ".panel-collapse.in .panel-body li, .panel-collapse.show .panel-body li")
                        registro["detalle"] = " ".join(elem.get_attribute("textContent").strip().split())
                    except Exception:
                        # Intento alternativo más genérico por si las clases 'in'/'show' no se detectan bien
                         try:
                            # Buscamos cualquier body dentro de este panel específico que sea visible
                            elems = panel.find_elements(By.CSS_SELECTOR, ".panel-body li")
                            for el in elems:
                                if el.is_displayed():
                                    registro["detalle"] = " ".join(el.get_attribute("textContent").strip().split())
                                    break
                         except Exception:
                            pass
                    
                except Exception as e:
                    logger.warning(f"    Panel {idx}: Error al expandir/leer detalle - {e}")

                # Validar campos obligatorios
                # Nota: lugar_detalle en BA a veces viene solo del PDF. No lo forzamos aquí estrictamente si no está en el HTML.
                if registro["infraccion"] and registro["importe"] and registro["detalle"]:
                    datos_completos = True
                    break
                else:
                    faltantes = []
                    if not registro["infraccion"]: faltantes.append("infraccion")
                    if not registro["importe"]: faltantes.append("importe")
                    if not registro["detalle"]: faltantes.append("detalle")
                    
                    if intento < 2:
                        logger.warning(f"    Panel {idx} (Intento {intento+1}/3): Faltan datos ({', '.join(faltantes)}). Reintentando...")
                        time.sleep(2)
            
            except Exception as e:
                logger.error(f"    Panel {idx} (Intento {intento+1}/3): Error parcial {e}")
                time.sleep(2)

        if registro is None: # Ya existe
            continue

        if not datos_completos:
             logger.warning(f"    Panel {idx}: ADVERTENCIA - Datos incompletos tras 3 intentos.")

        # Descargar PDF (siempre intentamos)
        try:
            link_imprimir = panel.find_element(
                By.XPATH, 
                ".//a[contains(text(), 'Imprimir') and not(contains(text(), 'Imprimir NI')) and not(contains(text(), 'Detalle'))]"
            )
            
            usar_detalle = False
            
            # Verificar si está deshabilitado
            # Chequeamos clase 'disabled' o atributo 'disabled'
            classes = link_imprimir.get_attribute("class") or ""
            attr_disabled = link_imprimir.get_attribute("disabled")
            
            if "disabled" in classes or attr_disabled:
                logger.info(f"    Panel {idx}: Botón 'Imprimir' bloqueado. Intentando 'Imprimir Detalle'...")
                usar_detalle = True
            
            if usar_detalle:
                try:
                    link_imprimir = panel.find_element(
                        By.XPATH,
                        ".//a[contains(text(), 'Imprimir Detalle')]"
                    )
                except Exception:
                    logger.warning(f"    Panel {idx}: No se encontró botón 'Imprimir Detalle' como fallback.")
                    raise Exception("Boton Imprimir bloqueado y Detalle no encontrado")

            ventanas_antes = driver.window_handles
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", link_imprimir)
            time.sleep(0.5)
            link_imprimir.click()
            time.sleep(2)
            
            ventanas_despues = driver.window_handles
            if len(ventanas_despues) > len(ventanas_antes):
                nueva_ventana = [v for v in ventanas_despues if v not in ventanas_antes][0]
                driver.switch_to.window(nueva_ventana)
                time.sleep(2)
                driver.close()
                driver.switch_to.window(ventanas_antes[0])
            
            time.sleep(3)
            pdf_descargado = obtener_ultimo_pdf(download_path)
            
            if pdf_descargado and registro["infraccion"]:
                nueva_ruta = renombrar_pdf_ba(pdf_descargado, download_path, patente, registro["infraccion"])
                logger.info(f"    PDF guardado: {os.path.basename(nueva_ruta)}")
                
                datos_pdf = extraer_datos_pdf(nueva_ruta)
                if datos_pdf["fecha"] and datos_pdf["hora"]:
                    registro["fecha_infraccion"] = f"{datos_pdf['fecha']} {datos_pdf['hora']}"
                elif datos_pdf["fecha"]:
                    registro["fecha_infraccion"] = datos_pdf["fecha"]
                
                if datos_pdf["lugar"]:
                    registro["lugar_detalle"] = datos_pdf["lugar"]
                    
        except Exception as e:
            # Asegurar volver a ventana principal si falló algo con las ventanas
            try:
                if len(driver.window_handles) > 1:
                    driver.switch_to.window(driver.window_handles[0])
            except Exception:
                pass
            logger.error(f"    Panel {idx}: Error descarga PDF - {e}")
        
        # Cerrar panel SIEMPRE al final para mantener orden
        try:
            boton_expandir = panel.find_element(By.CSS_SELECTOR, "a.expand, a[data-toggle='collapse'], .panel-heading a")
            # Volver a chequear estado actual
            is_expanded = boton_expandir.get_attribute("aria-expanded")
            if is_expanded == "true":
                logger.info(f"    Panel {idx}: Cerrando panel...")
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", boton_expandir)
                time.sleep(0.5)
                boton_expandir.click()
                time.sleep(1) # Esperar animación de cierre
        except Exception:
            pass

        if registro["infraccion"]:
            datos_pagina.append(registro)

    return datos_pagina


def consultar_multas_ba(patente: str, solver: AntiCaptchaSolver, driver: webdriver.Chrome, wait: WebDriverWait, ruta_descargas: str) -> Tuple[List[dict], webdriver.Chrome, WebDriverWait]:
    """Consulta multas en Provincia de Buenos Aires (usa driver existente)."""

    fecha_anotacion = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    todos_los_datos = []
    
    MAX_REINTENTOS_BA = 3
    
    for intento in range(1, MAX_REINTENTOS_BA + 1):
        try:
            logger.info(f"\n  Ingresando a Prov. Buenos Aires (intento {intento})...")
            driver.get(CONFIG.URL_BA)
            time.sleep(5)

            # Ingresar dominio
            try:
                input_dominio = wait.until(
                    EC.presence_of_element_located((By.XPATH, "//input[@placeholder='Ej.: FLY888']"))
                )
            except Exception:
                input_dominio = wait.until(
                    EC.presence_of_element_located((By.XPATH, "//label[contains(text(),'Dominio')]/following::input[1]"))
                )

            input_dominio.clear()
            input_dominio.send_keys(patente)

            # Resolver captcha
            time.sleep(2)
            sitekey = get_recaptcha_sitekey(driver)
            token = solver.solve_recaptcha_v2(website_url=CONFIG.URL_BA, website_key=sitekey)
            inject_recaptcha_token(driver, token)
            time.sleep(2)

            # Click en buscar
            try:
                boton = wait.until(EC.element_to_be_clickable((By.ID, "calltoaction")))
                boton.click()
            except Exception:
                try:
                    boton = wait.until(
                        EC.element_to_be_clickable((By.XPATH, "//button[contains(@class, 'bt-form-search')]"))
                    )
                    boton.click()
                except Exception:
                    boton = driver.find_element(By.XPATH, "//button[contains(text(), 'BUSCAR')]")
                    boton.click()

            # Esperar resultado o error con polling
            logger.info("  BA: Esperando respuesta del sitio...")
            tiempo_inicio = time.time()
            error_critico = False
            
            
            # Aumentamos el tiempo de espera a 60 segundos para dar tiempo a que aparezca el mensaje
            while time.time() - tiempo_inicio < 60:
                # 1. Chequear error crítico: "Error al realizar la consulta por dominio"
                # Usamos múltiples estrategias para asegurar detección
                # Eliminamos sleep(10) para hacer polling más rápido (cada 1s abajo)
                
                logger.debug("  BA: Verificando mensajes de error...")
                xpaths_error = [
                    "//div[contains(@class, 'alert-danger') and contains(., 'Error al realizar la consulta por dominio')]",
                    "//*[contains(text(), 'Error al realizar la consulta por dominio')]",
                    "//div[contains(@class, 'alert') and contains(., 'intente nuevamente')]"
                ]
                
                found_error = False
                for xpath in xpaths_error:
                    try:
                        elems = driver.find_elements(By.XPATH, xpath)
                        for elem in elems:
                            if elem.is_displayed():
                                logger.warning(f"  BA: DETECTADO ERROR CRÍTICO: 'Error al realizar la consulta por dominio'")
                                mensaje_error_amigable = f" *Atención:* El robot de MULTAS - BA: DETECTADO ERROR CRÍTICO: Error al realizar la consulta por dominio.\n\n📅 *Fecha y Hora:* {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}\n🛑"
                                enviar_mensaje_slack(mensaje_error_amigable)
                                found_error = True
                                break
                    except:
                        pass
                    if found_error: break
                
                if found_error:
                    error_critico = True
                    break

                # 2. Chequear error de Captcha
                try:
                    error_captcha = driver.find_element(By.XPATH, "//*[contains(text(), 'Verifique el Captcha')]")
                    if error_captcha.is_displayed():
                         logger.warning("  BA: DETECTADO Error de Captcha")
                         error_critico = True
                         break
                except:
                    pass
                
                # 3. Chequear éxito: "El dominio no posee infracciones"
                # Usamos lista de xpaths para mayor robustez
                xpaths_success = [
                    "//div[contains(@class, 'alert-success') and contains(., 'El dominio no posee infracciones')]",
                    "//*[contains(text(), 'El dominio no posee infracciones')]"
                ]
                
                success_found = False
                for xpath in xpaths_success:
                    try:
                        msgs = driver.find_elements(By.XPATH, xpath)
                        for msg in msgs:
                            if msg.is_displayed():
                                logger.info("  BA: DETECTADO 'El dominio no posee infracciones'. Terminando búsqueda para esta patente.")
                                mensaje_error_amigable = f" *Atención:* El robot de MULTAS - BA: DETECTADO 'El dominio no posee infracciones.\n\n📅 *Fecha y Hora:* {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}\n🛑"
                                enviar_mensaje_slack(mensaje_error_amigable)
                                success_found = True
                                break
                    except:
                        pass
                    if success_found: break
                
                if success_found:
                    return todos_los_datos, driver, wait
                
                # 4. Chequear éxito: Presencia de paginación o cards (indica resultados)
                try:
                    if driver.find_elements(By.CSS_SELECTOR, "ul.pagination") or driver.find_elements(By.XPATH, "//div[contains(@class, 'card')]"):
                        break # Asumimos éxito y salimos del polling para extraer
                except:
                    pass
                
                time.sleep(1)
            
            if error_critico:
                logger.warning(f"  BA: Se detectó un error crítico. Reiniciando Chrome (Intento {intento}/{MAX_REINTENTOS_BA})...")
                
                # Cerrar navegador actual
                try:
                    cerrar_driver(driver)
                except Exception:
                    pass

                # Crear nueva instancia
                driver = crear_driver(ruta_descargas)
                wait = WebDriverWait(driver, 15)
                time.sleep(2)
                continue

            # Extraer datos con paginación
            pagina_actual = 1
            while True:
                logger.info(f"  BA: Procesando página {pagina_actual}...")
                time.sleep(3)

                nuevos_datos = extraer_datos_pagina_ba(driver, wait, patente, fecha_anotacion, ruta_descargas)
                todos_los_datos.extend(nuevos_datos)

                # Paginación
                try:
                    active = driver.find_element(By.CSS_SELECTOR, "ul.pagination li.page-item.active")
                    next_li = active.find_element(
                        By.XPATH, "following-sibling::li[contains(@class, 'page-item')]"
                    )
                    link = next_li.find_element(By.TAG_NAME, "a")
                    link.click()
                    pagina_actual += 1
                except Exception:
                    break

            break  # Éxito, salir del bucle de reintentos

        except Exception as e:
            logger.error(f"  BA: Error intento {intento} - {e}")
            if intento < MAX_REINTENTOS_BA:
                logger.info("  BA: Reiniciando Chrome por error...")
                try:
                    cerrar_driver(driver)
                except Exception:
                    pass
                driver = crear_driver(ruta_descargas)
                wait = WebDriverWait(driver, 15)
                time.sleep(3)

    logger.info(f"  BA: {len(todos_los_datos)} multas nuevas")
    return todos_los_datos, driver, wait


def datos_conductor(multas_patente: List[dict]) -> None:
    """
    Enriquece la lista de multas con información del conductor obtenida de uss_historico.
    Se conecta a Supabase, descarga el historial de la patente y cruza fechas.
    """
    if not multas_patente:
        return

    # Obtener la patente común de la lista
    patente = None
    for m in multas_patente:
        if m.get("patente"):
            patente = m.get("patente")
            break
    
    if not patente:
        return

    # Subfunción para obtener la colección de uss_historico
    def obtener_coleccion_uss() -> List[dict]:
        url = f"{CONFIG.SUPABASE_URL}/rest/v1/uss_historico"
        headers = {
            "apikey": CONFIG.SUPABASE_KEY,
            "Authorization": f"Bearer {CONFIG.SUPABASE_KEY}",
        }
        # Intentamos filtrar por patente en la query para eficiencia
        params = {
            "select": "*",
            "patente": f"eq.{patente}"
        }
        
        for intento in range(CONFIG.MAX_REINTENTOS):
            try:
                # Timeout corto porque es una consulta simple
                r = requests.get(url, headers=headers, params=params, timeout=15)
                if r.status_code == 200:
                    return r.json()
                else:
                    logger.warning(f"  Warning: No se pudo obtener historial conductor ({r.status_code}) - Intento {intento+1}")
            except Exception as e:
                logger.error(f"  Error consultando uss_historico (Intento {intento+1}): {e}")
            
            if intento < CONFIG.MAX_REINTENTOS - 1:
                time.sleep(2)
        
        return []

    # 1. Obtener datos históricos
    coleccion_uss = obtener_coleccion_uss()
    if not coleccion_uss:
        logger.warning(f"No se pudo obtener historial de conductores para patente {patente}")
        # Asignar mensaje de error a todas las multas si falla la conexión
        for multa in multas_patente:
             msg = "Error al consultar historial de conductores"
             current_obs = multa.get("observaciones") or ""
             multa["observaciones"] = f"{current_obs} | {msg}" if current_obs else msg
        return

    logger.info(f"  Analizando {len(coleccion_uss)} registros históricos de conductores...")

    # 2. Iterar multas y cruzar fechas
    for multa in multas_patente:
        fecha_infraccion_str = multa.get("fecha_infraccion")
        if not fecha_infraccion_str:
            continue

        # Intentar parsear la fecha de infracción con varios formatos
        dt_infraccion = None
        formatos_posibles = [
            "%Y-%m-%d %H:%M:%S", # Formato interno preferido
            "%d/%m/%Y %H:%M",    # Común en webs
            "%Y-%m-%d %H:%M",
            "%d-%m-%Y %H:%M",
            "%d/%m/%Y",          # Solo fecha (asume 00:00:00)
            "%Y-%m-%d"
        ]

        for fmt in formatos_posibles:
            try:
                dt_infraccion = datetime.strptime(fecha_infraccion_str, fmt)
                break
            except ValueError:
                continue
        
        if not dt_infraccion:
            continue

        # Filtro: Solo procesar multas desde el 23 de Diciembre de 2025 en adelante
        fecha_limite = datetime(2025, 12, 23)
        if dt_infraccion < fecha_limite:
            continue

        rango_encontrado = False

        # Buscar coincidencia en el historial
        for registro in coleccion_uss:
            # Validación extra de patente por si acaso
            if registro.get("patente") and registro.get("patente") != patente:
                continue

            inicio_str = registro.get("fecha_hora_inicio")
            final_str = registro.get("fecha_hora_final")

            if not inicio_str or not final_str:
                continue

            try:
                # Limpiar formato ISO 8601 de Supabase (ej: 2025-11-03T16:57:00+00:00)
                # Quitamos T, zona horaria y decimales para comparación simple (naive)
                inicio_clean = inicio_str.replace("T", " ").split("+")[0].split(".")[0]
                final_clean = final_str.replace("T", " ").split("+")[0].split(".")[0]

                dt_inicio = datetime.strptime(inicio_clean, "%Y-%m-%d %H:%M:%S")
                dt_fin = datetime.strptime(final_clean, "%Y-%m-%d %H:%M:%S")

                # Verificar rango
                if dt_inicio <= dt_infraccion <= dt_fin:
                    rango_encontrado = True
                    # ¡Coincidencia encontrada!
                    multa["datos_conductor"] = registro
                    
                    # Asignamos conductor responsable para la DB
                    conductor = registro.get("conductor")
                    if conductor:
                        multa["conductor_responsable"] = conductor
                        logger.info(f"    -> Conductor identificado: {conductor} (Acta: {multa.get('infraccion')})")
                    else:
                        msg = "consultar nombre del conductor con logística"
                        current_obs = multa.get("observaciones") or ""
                        multa["observaciones"] = f"{current_obs} | {msg}" if current_obs else msg

                    # Asignar ibutton para la DB
                    ibutton = registro.get("ibutton")
                    if ibutton:
                        multa["ibutton"] = ibutton
                    else:
                        msg = "No se encontro el ibutton, tener en cuenta"
                        current_obs = multa.get("observaciones") or ""
                        multa["observaciones"] = f"{current_obs} | {msg}" if current_obs else msg
                    
                    # Salimos del bucle de historial (ya encontramos el conductor para esta multa)
                    break
            
            except Exception:
                # Si falla el parseo de una fecha del historial, ignoramos ese registro
                continue

        # Si no se encontró ningún rango de fecha
        if not rango_encontrado:
            msg = "No se encontro el rango de fecha, por favor revisar con logistica para obtener dato de conductor y ibutton"
            current_obs = multa.get("observaciones") or ""
            multa["observaciones"] = f"{current_obs} | {msg}" if current_obs else msg


# =============================================================================
# FUNCIÓN WORKER PARA PROCESAMIENTO PARALELO
# =============================================================================
_lock = threading.Lock()
_contador_procesadas = 0

def _procesar_patente_worker(args) -> List[dict]:
    """
    Worker que procesa una sola patente con su propio driver de Chrome.
    """
    global _contador_procesadas
    patente, solver, ruta_descargas, ruta_subidos, total_patentes = args

    multas_patente = []
    driver = None

    # Establecer contexto de patente para todos los logs de este thread
    set_patente_context(patente)

    try:
        with _lock:
            _contador_procesadas += 1
            current = _contador_procesadas

        log(f"========== INICIO PATENTE ({current}/{total_patentes}) ==========")

        # Crear driver propio para este worker
        driver = crear_driver(ruta_descargas)
        wait = WebDriverWait(driver, 15)

        # 1. Consultar CABA
        log("Consultando CABA...")
        try:
            multas_caba = consultar_multas_caba(patente, solver, driver, wait, ruta_descargas)
            multas_patente.extend(multas_caba)
            log(f"CABA finalizado: {len(multas_caba)} multas nuevas")
        except Exception as e:
            log(f"CABA error: {e}", "error")

        # 2. Consultar Provincia de Buenos Aires
        log("Consultando Provincia BA...")
        try:
            multas_ba, driver, wait = consultar_multas_ba(patente, solver, driver, wait, ruta_descargas)
            multas_patente.extend(multas_ba)
            log(f"BA finalizado: {len(multas_ba)} multas nuevas")
        except Exception as e:
            log(f"BA error: {e}", "error")

        # Resumen de la patente
        total_multas = len(multas_patente)
        if total_multas == 0:
            log(f"========== FIN PATENTE - SIN MULTAS ({current}/{total_patentes}) ==========")
            return []

        # Buscar datos del conductor
        datos_conductor(multas_patente)

        # Insertar en base de datos
        log(f"Guardando {total_multas} multas en base de datos...")
        insertados, errores = insertar_multas_en_db(multas_patente)

        # Subir PDFs
        subir_todos_los_pdfs(ruta_descargas, ruta_subidos)

        log(f"========== FIN PATENTE - {insertados} GUARDADAS ({current}/{total_patentes}) ==========")
        return multas_patente

    except Exception as e:
        log(f"ERROR FATAL: {e}", "error")
        return []

    finally:
        clear_patente_context()
        if driver:
            cerrar_driver(driver)


# =============================================================================
# FUNCIÓN PRINCIPAL
# =============================================================================
def procesar_todas_las_patentes(cfg) -> List[dict]:
    """
    Proceso principal PARALELIZADO:
    1. Obtiene patentes de Supabase
    2. Procesa múltiples patentes en paralelo (cada una con su propio Chrome)
    3. Agrupa todos los resultados en una sola colección
    """
    global _contador_procesadas
    _contador_procesadas = 0

    # Rutas desde config.ini
    ruta_descargas = get_absolute_path(cfg['rutas']['ruta_descargas'])
    ruta_subidos = get_absolute_path(cfg['rutas']['ruta_carga'])

    logger.info("=" * 70)
    logger.info("BOT DE CONSULTA DE MULTAS - CABA Y PROVINCIA DE BUENOS AIRES")
    logger.info(f"MODO PARALELO: {MAX_WORKERS} workers simultáneos")
    logger.info("=" * 70)

    # Inicializar ChromeDriver una sola vez
    inicializar_chromedriver()
    # Crear carpeta de descargas
    os.makedirs(ruta_descargas, exist_ok=True)

    # Verificar balance anti-captcha
    solver = AntiCaptchaSolver(CONFIG.ANTICAPTCHA_API_KEY)
    try:
        balance = solver.get_balance()
        logger.info(f"Balance anti-captcha: ${balance:.4f}")
        if balance <= 0:
            logger.critical("ERROR: Balance insuficiente")
            sys.exit(1)
    except Exception as e:
        logger.critical(f"Error verificando balance: {e}")
        sys.exit(1)

    # Diagnóstico de conexión a Supabase (verifica que INSERT funcione)
    if not diagnosticar_conexion_supabase():
        logger.critical("ERROR: No se puede insertar en la base de datos.")
        logger.critical("Solucionar el problema de RLS antes de continuar.")
        sys.exit(1)

    # Obtener patentes
    patentes = obtener_patentes()

    # ============================================================
    # MODO PRUEBA: Usar solo esta patente
    # Comentar estas líneas para usar todas las patentes de la BD
    # ============================================================
    #patentes = ["AH138YE"]
    #patentes = ["AG628GG"]

    # logger.info(f"*** MODO PRUEBA: Usando solo patente {patentes[0]} ***")
    # ============================================================

    total_patentes = len(patentes)
    logger.info(f"Total de patentes a procesar: {total_patentes}")
    logger.info(f"Iniciando procesamiento paralelo con {MAX_WORKERS} workers...")

    # Colección unificada de todas las multas
    todas_las_multas = []

    # Preparar argumentos para cada worker
    args_list = [
        (patente, solver, ruta_descargas, ruta_subidos, total_patentes)
        for patente in patentes
    ]

    # Procesar en paralelo usando ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=MAX_WORKERS, thread_name_prefix="Worker") as executor:
        # Enviar todas las tareas
        futures = {executor.submit(_procesar_patente_worker, args): args[0] for args in args_list}

        # Recolectar resultados a medida que se completan
        for future in as_completed(futures):
            patente = futures[future]
            try:
                multas = future.result()
                if multas:
                    todas_las_multas.extend(multas)
                    logger.info(f"Patente {patente} completada. Total acumulado: {len(todas_las_multas)} multas")
            except Exception as e:
                logger.error(f"Error obteniendo resultado de patente {patente}: {e}")

    logger.info("=" * 70)
    logger.info(f"PROCESAMIENTO PARALELO COMPLETADO")
    logger.info(f"Total multas encontradas: {len(todas_las_multas)}")
    logger.info("=" * 70)

    return todas_las_multas



def enviar_mensaje_slack(mensaje):
    """
    Envía un mensaje de texto a un canal de Slack usando slack_sdk.
    """
    # Inicializar el cliente
    client = WebClient(token=SLACK_BOT_TOKEN)

    try:
        # Intentar enviar el mensaje
        print(f"Intentando enviar mensaje a {CHANNEL_ID}...")
        response = client.chat_postMessage(
            channel=CHANNEL_ID,
            text=mensaje
        )
        print(f"✅ Mensaje enviado con éxito! ID: {response['ts']}")
        return True

    except SlackApiError as e:
        print(f"❌ Error enviando mensaje: {e.response['error']}")
        return False
# =============================================================================
# PUNTO DE ENTRADA
# =============================================================================
def bot_run(cfg, mensaje="Demo"):
    global CONFIG

    mensaje_error_amigable = f" *Atención:* El robot de MULTAS esta iniciando.\n\n📅 *Fecha y Hora:* {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}\n🛑"
    enviar_mensaje_slack(mensaje_error_amigable)
    
    logger.info("=== INICIO DEL BOT MULTAS ===")

    # Rutas desde config.ini
    ruta_descargas = get_absolute_path(cfg['rutas']['ruta_descargas'])
    ruta_subidos = get_absolute_path(cfg['rutas']['ruta_carga'])

    # Limpieza inicial: Eliminar carpetas y contenido previo
    for carpeta in [ruta_descargas, ruta_subidos]:
        if carpeta and os.path.exists(carpeta):
            try:
                shutil.rmtree(carpeta)
                logger.info(f"Carpeta eliminada para limpieza inicial: {carpeta}")
            except Exception as e:
                logger.error(f"Error eliminando carpeta {carpeta}: {e}")

    # Inicializar CONFIG (para Supabase, URLs, etc.)
    CONFIG = Config()

    validar_configuracion(ruta_descargas, ruta_subidos)

    logger.info("Configuración cargada correctamente")
    logger.info(f"Descargas: {ruta_descargas}")
    logger.info(f"Subidos: {ruta_subidos}")
    
    try:

        
        todas_las_multas = procesar_todas_las_patentes(cfg)
        
        # Resumen final
        logger.info("=" * 70)
        logger.info("RESUMEN FINAL")
        logger.info("=" * 70)
        logger.info(f"Total multas nuevas encontradas: {len(todas_las_multas)}")
        
        # Contar por lugar
        multas_caba = [m for m in todas_las_multas if m["lugar"] == "CABA"]
        multas_ba = [m for m in todas_las_multas if m["lugar"] == "Provincia de Buenos Aires"]
        
        logger.info(f"  - CABA: {len(multas_caba)}")
        logger.info(f"  - Provincia de Buenos Aires: {len(multas_ba)}")
        
        # Guardar en JSON
        if todas_las_multas:
            archivo_salida = "multas_unificadas.json"
            with open(archivo_salida, "w", encoding="utf-8") as f:
                json.dump(todas_las_multas, f, ensure_ascii=False, indent=2)
            logger.info(f"Resultados guardados en: {archivo_salida}")
        
        # Mostrar detalle
        if todas_las_multas:
            logger.info("-" * 70)
            logger.info("DETALLE DE MULTAS ENCONTRADAS")
            logger.info("-" * 70)
            for i, multa in enumerate(todas_las_multas, 1):
                logger.info(f"#{i} | {multa['patente']} | {multa['lugar']}")
                logger.info(f"   Infracción: {multa['infraccion']}")
                logger.info(f"   Fecha: {multa['fecha_infraccion']}")
                logger.info(f"   Importe: {multa['importe']}")
                logger.info(f"   Detalle: {multa['detalle'][:60]}..." if len(multa['detalle']) > 60 else f"   Detalle: {multa['detalle']}")
        
        logger.info("=" * 70)
        logger.info("PROCESO FINALIZADO")
        logger.info("=" * 70)

        # Intentar subir PDFs si existe la función (no definida aquí, pero por si acaso)
        # try:
        #     #subir_todos_los_pdfs()
        # except Exception:
        #     pass
        mensaje_error_amigable = f" *Atención:* El robot de MULTAS a FINALIZADO .\n\n📅 *Fecha y Hora:* {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}\n🛑"
        enviar_mensaje_slack(mensaje_error_amigable)
    except KeyboardInterrupt:
        logger.warning("Proceso interrumpido por el usuario.")
    except Exception as e:
        logger.critical(f"Error fatal en la ejecución principal: {e}")
