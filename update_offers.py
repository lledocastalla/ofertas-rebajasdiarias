#!/usr/bin/env python3
"""
update_offers.py — RebajasDiarias: busca ofertas reales en Amazon.es y actualiza
offers.json en el repo lledocastalla/ofertas-rebajasdiarias.

Diseño (ver RASPI_REBAJASDIARIAS.md):
- Usa la sesión de Chromium ya logueada en Amazon (perfil persistente en
  ~/.rebajas_chrome_profile, logueado manualmente una vez por VNC), en modo headless.
- Cada ejecución sondea un subconjunto ALEATORIO de keywords por categoría (para no tardar
  horas en una Raspberry Pi 3B) y FUSIONA los resultados nuevos con los ya existentes en
  offers.json por ASIN — nunca sustituye el catálogo entero de golpe, así que categorías no
  tocadas en una ejecución concreta no pierden sus ofertas.
- Filtra descuento mínimo 30%.
- Regla de seguridad crítica: si el scraping falla (Amazon bloquea, cambia el HTML, sin red,
  etc.) o el catálogo resultante tiene menos del mínimo aceptable de productos, ABORTA sin
  tocar offers.json ni hacer commit/push. Nunca se deja la app sin ofertas por un fallo puntual.
"""

import atexit
import collections
import fcntl
import io
import json
import os

# --- Forzar IPv4 (14-oct-2026): IPv6 de la Pi roto pero preferido -> colgaba Firestore/Amazon
# intermitentemente. Resolver nativo gRPC + getaddrinfo IPv4. Antes de importar firebase/grpc. ---
os.environ.setdefault("GRPC_DNS_RESOLVER", "native")
import socket as _socket
_orig_gai = _socket.getaddrinfo
def _gai_ipv4(host, port, family=0, *a, **k):
    return _orig_gai(host, port, _socket.AF_INET, *a, **k)
_socket.getaddrinfo = _gai_ipv4
import random
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zipfile
import zlib
from datetime import datetime, timedelta, timezone
from urllib.parse import quote_plus

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.common.exceptions import TimeoutException

import multitienda_feeds
from multitienda_feeds import fetch_multitienda_offers
# 15 sep 2026, ver quiksilver_roxy_scraper.py -- import circular a propósito (ese módulo hace
# "import update_offers as uo" para reusar build_driver()/parse_price()): funciona porque los
# dos solo se usan dentro de funciones, nunca al cargar el módulo, así que para cuando de verdad
# se llaman ambos archivos ya han terminado de importarse del todo. Probado con
# `python3 -c "import update_offers"` sin errores tras añadir esto.
from quiksilver_roxy_scraper import fetch_quiksilver_roxy_offers
# 20 sep 2026, mismo motivo/patrón que la línea de arriba (import circular a propósito).
from groupeseb_toysrus_scraper import fetch_groupeseb_toysrus_offers
import amazon_paapi as paapi

# --- Configuración ---
HOME = os.path.expanduser("~")
PROFILE_DIR = f"{HOME}/.rebajas_chrome_profile"
REPO_DIR = f"{HOME}/ofertas-rebajasdiarias"
OFFERS_PATH = f"{REPO_DIR}/offers.json"
# Candado compartido con check_submissions.py (26 ago 2026, ver ese archivo): evita que los dos
# procesos hagan git pull/commit/push sobre el mismo repo a la vez -- este script (ciclo normal
# de 3h) espera su turno (lock bloqueante); check_submissions.py, que dispara cada pocos
# minutos, se sale sin más si lo encuentra ocupado y lo reintenta en su próximo disparo.
REPO_LOCK_PATH = f"{HOME}/.rebajas_update_lock"
# PID del ciclo normal en marcha (14 sep 2026, ver keyword_alert_search.py) -- solo existe
# mientras main() tiene el candado de arriba tomado, se borra solo al terminar (atexit). Deja
# que la búsqueda de una alerta de palabra clave lo pause (SIGSTOP) mientras dura su propia
# búsqueda rápida y lo reanude (SIGCONT) al terminar, en vez de competir por CPU con él en una
# Pi con pocos recursos (pedido explícito: "así no se satura la Pi").
UPDATE_OFFERS_PID_PATH = f"{HOME}/.rebajas_update_pid"
# Candado de "solo un scraping a la vez" (18 sep 2026, incidente real: la Pi se reinició, el
# ciclo del @reboot se quedó congelado sin soltar sus ~90 procesos de Chrome, y 2h después el
# cron normal lanzó OTRO ciclo por encima sin saber que ya había uno a medias -- entre los dos
# dejaron la Pi sin memoria y el catálogo 16h sin publicar). A diferencia de REPO_LOCK_PATH (que
# solo protege el commit/push final y es bloqueante -- espera su turno), este se toma NADA MÁS
# empezar y es NO bloqueante: si ya hay un ciclo scrapeando, este se sale al momento en vez de
# arrancar Chrome por encima y competir por RAM/CPU. Un ciclo legítimamente pausado (SIGSTOP por
# una alerta en vivo, ver UPDATE_OFFERS_PID_PATH) sigue reteniendo este candado mientras dura la
# pausa -- justo lo que se quiere, que nadie más arranque mientras tanto.
SCRAPE_LOCK_PATH = f"{HOME}/.rebajas_scrape_lock"
CHROMEDRIVER_PATH = "/usr/bin/chromedriver"
CHROMIUM_PATH = "/usr/bin/chromium"
AFFILIATE_TAG = "rebajasdiar05-21"

# Catálogo ampliado para el buscador (26 ago 2026, ver generate_extended_catalog() en
# multitienda_feeds.py y RASPI_REBAJASDIARIAS.md §8 punto 17): archivo APARTE de offers.json,
# no se fusiona ni se poda como el catálogo normal -- cada vez que se regenera se sustituye
# entero (es un volcado del feed de origen filtrado por descuento, no algo que "se descubra"
# progresivamente). Solo se regenera cada EXTENDED_CATALOG_MIN_HOURS (descargar los 7 feeds
# completos de Leroy Merlin tarda ~2 minutos, no es para cada ciclo de 3 horas) -- throttle por
# archivo de estado, mismo patrón que NEW_BADGE_MIN_GAP_HOURS.
EXTENDED_CATALOG_PATH = f"{REPO_DIR}/catalog_extended.json"
EXTENDED_CATALOG_STATE_PATH = f"{HOME}/.rebajas_catalog_extended_state.json"
EXTENDED_CATALOG_MIN_HOURS = 20
EXTENDED_CATALOG_MIN_ITEMS = 500  # red de seguridad: si algo raro pasa y sale casi vacío, no
                                   # se publica (mismo espíritu que MIN_TOTAL_OFFERS de abajo)


def _should_regenerate_extended_catalog():
    try:
        with open(EXTENDED_CATALOG_STATE_PATH) as f:
            last = datetime.fromisoformat(json.load(f)["last_generated"])
    except Exception:
        return True
    return (datetime.now().astimezone() - last).total_seconds() >= EXTENDED_CATALOG_MIN_HOURS * 3600


def _mark_extended_catalog_generated(now_iso):
    try:
        with open(EXTENDED_CATALOG_STATE_PATH, "w") as f:
            json.dump({"last_generated": now_iso}, f)
    except Exception:
        pass

# Aviso por Telegram cuando se suben ofertas nuevas (bot creado 6 ago 2026, ver
# RASPI_REBAJASDIARIAS.md). Sin librerías nuevas: urllib de la stdlib basta para un POST simple.
# Token fuera de git desde el 14 ago 2026 (aviso de GitGuardian, estaba hardcodeado aquí) —
# mismo patrón que FIREBASE_CREDENTIALS_PATH: archivo local fuera del repo, con el token en
# texto plano y nada más.
TELEGRAM_BOT_TOKEN_PATH = f"{HOME}/.rebajas_telegram_bot_token"


def _load_telegram_bot_token():
    try:
        with open(TELEGRAM_BOT_TOKEN_PATH) as f:
            return f.read().strip()
    except FileNotFoundError:
        return None


TELEGRAM_BOT_TOKEN = _load_telegram_bot_token()
TELEGRAM_CHAT_ID = "1338347086"

# Grupo público "REBAJAS DIARIAS" (supergrupo con Temas/forum activado), añadido 11 ago 2026 a
# petición del usuario para publicar ahí las ofertas más destacadas de la app/web, repartidas
# por tema según categoría. A diferencia de TELEGRAM_CHAT_ID de arriba (aviso privado al
# usuario en cada push), esto es contenido público para los miembros del grupo.
TELEGRAM_GROUP_CHAT_ID = "-1002409782408"
# Mismo criterio que "Ofertas del día"/Flash en la app (ver OffersService.flashOffers /
# dailyDeals en lib/services/offers_service.dart): solo lo más llamativo, no el catálogo entero.
TELEGRAM_DEAL_DISCOUNT_THRESHOLD = 50
# Nada fijo: el usuario pidió explícitamente (11 ago 2026) que los temas del grupo se creen
# solo cuando una categoría tiene ofertas destacadas activas y se BORREN en cuanto se quede sin
# ninguna, en vez de tener un tema permanente por categoría. Este archivo (fuera del repo, local
# a la Pi, mismo patrón que GROUP_STATE_PATH) recuerda qué tema (message_thread_id) hay abierto
# ahora mismo para cada categoría y qué ASINs ya se han publicado en él, para no repetir el
# mismo producto en cada ejecución del cron mientras siga siendo destacado.
TELEGRAM_TOPICS_STATE_PATH = f"{HOME}/.rebajas_telegram_topics.json"
# Únicos 7 valores de icon_color que acepta la Bot API para temas de un forum (paleta fija de
# Telegram, no vale cualquier RGB). Cada categoría recibe siempre el mismo color (hash estable
# del nombre, no random.choice, para que no cambie de un tema borrado/recreado al siguiente) —
# así cada categoría es visualmente distinta y reconocible en la lista de temas del grupo.
TELEGRAM_TOPIC_ICON_COLORS = [
    0x6FB9F0,  # azul
    0xFFD67E,  # amarillo
    0xCB86DB,  # morado
    0x8EEE98,  # verde
    0xFF93B2,  # rosa
    0xFB6F5F,  # rojo
    0xCC46D8,  # naranja/magenta (7º valor válido, visto en la respuesta real de la API)
]
# Tema especial (11 ago 2026, a petición del usuario: "en todas las ofertas de telegram deben
# de estar todas"): a diferencia del resto de temas por categoría (solo lo destacado, ver
# _is_standout_offer), este reúne TODO el catálogo, igual que la pestaña "Todas las Ofertas" de
# la app. No es una categoría real de KEYWORDS_BY_CATEGORY, se trata aparte en
# sync_telegram_group_topics().
TELEGRAM_ALL_OFFERS_CATEGORY = "Todas las Ofertas"

MIN_DISCOUNT_PERCENT = 30
# Tope de sensatez: un descuento calculado por encima de esto casi seguro viene de un "precio
# anterior" inflado por el vendedor (List Price/RRP nunca vendido de verdad), no de una rebaja
# real — un -94% no es creíble. Se descarta la oferta entera en vez de publicarla con un
# descuento que no nos consta que sea genuino (detectado el 7 ago 2026, el usuario vio ofertas así
# en la web y preguntó por qué). NO se aplica a productos realmente gratis (precio 0€, típico de
# libros Kindle en promoción) — ahí un -100% es literal, no un precio de referencia inflado; ver
# el `price > 0` en la condición de más abajo.
MAX_DISCOUNT_PERCENT = 80
KEYWORDS_PER_CATEGORY_RANGE = (1, 2)  # nº de keywords por categoría, aleatorio cada ejecución
                                       # (Pi 3B con 1GB RAM: mejor pocas por ejecución y que la
                                       # fusión por ASIN vaya cubriendo el resto en el tiempo)
CAMPAIGN_KEYWORDS_MAX = 12             # keywords para la categoría en "boost" durante una campaña
                                        # activa (ver _active_campaign_categories) -- barre hasta
                                        # esta cantidad de golpe (antes 3-4 al azar, "un ciclo
                                        # especial" pedido por el usuario para Vuelta al Cole:
                                        # con esto, una categoría de campaña con <=12 keywords
                                        # -- su caso -- se cubre ENTERA en el primer ciclo que
                                        # toque en vez de necesitar varios ciclos al azar; para
                                        # una categoría de campaña más grande, sigue acotado a
                                        # 12 por ciclo, no la barre entera de golpe)
MAX_PRODUCTS_PER_KEYWORD = 8
MIN_TOTAL_OFFERS = 15           # si el catálogo final (tras fusionar) tiene menos, aborta
PAGE_LOAD_TIMEOUT = 75           # medido en la propia Pi 3B: una búsqueda tarda ~50s de media
STALE_AFTER_DAYS = 2             # una oferta que lleva sin verse este tiempo se retira (probablemente
                                  # ya no exista o el descuento haya desaparecido). Antes 10 días,
                                  # bajado a 2 a petición del usuario (sesión 5 ago 2026) — las
                                  # favoritas de alguien no se ven afectadas por esto: siguen vivas
                                  # aparte en watched_prices.json (ver favoritos vigilados más abajo)
STORE_CATALOG_CAP = 1500         # 14 dic 2026, pedido del usuario: los feeds grandes de
                                  # outlet/marca (Adidas, Stylevana, Deporte Outlet, Footlocker,
                                  # Perfumería Comas) devuelven miles de productos con descuento
                                  # real -- sin tope, offers.json llegó a 27 MB/39.895 ofertas y
                                  # el fetch() de la web (20s de margen) abortaba en conexiones
                                  # lentas, dejando el hero en blanco y los filtros de la portada
                                  # sin pintar. No es una poda por antigüedad como STALE_AFTER_DAYS
                                  # ni la retirada inmediata de feed de más abajo -- es un tope de
                                  # tamaño: de cada tienda en CAPPED_STORES solo se publican las
                                  # STORE_CATALOG_CAP con mayor descuento real; el resto del feed
                                  # se sigue descargando y evaluando cada ciclo igual, solo no
                                  # entra en offers.json si no está entre las mejores. Amazon no
                                  # lleva tope: su volumen ya se mantiene bajo gracias a
                                  # refresh_amazon_offers() + STALE_AFTER_DAYS.
CAPPED_STORES = {"adidas", "stylevana", "deporteoutlet", "footlocker", "perfumeriacomas"}
INTER_SEARCH_DELAY_RANGE = (4, 15)  # pausa entre cada búsqueda individual dentro de una ejecución
                                     # (antes 1.5-3.5s; más larga = menos parece un bot golpeando
                                     # Amazon a ritmo constante)
# 15 sep 2026, aviso real del usuario tras varios colapsos reales de la Pi (swap al 100%, dejó
# de responder, hubo que cortarle la luz): "esto debemos de solucionarlo... busca alguna
# pequeña solución (parche)". El bucle principal abre UN Chrome y lo mantiene vivo durante todo
# el ciclo (puede ser horas, cientos de búsquedas seguidas incluyendo las visitas a fichas de
# producto para reclasificar Alertas) -- patrón clásico de fuga de memoria en sesiones largas
# de Chrome/Selenium (caché, historial, procesos renderer acumulándose). No sustituye al Pi 5
# con más RAM que se va a pedir, pero reduce la presión real mientras tanto: reiniciar el
# navegador entero cada N búsquedas libera lo acumulado antes de que se convierta en el mismo
# problema de siempre.
DRIVER_RESTART_EVERY_N_SEARCHES = 40

# El cron dispara este script varias veces al día, pero arrancar SIEMPRE justo a la hora exacta,
# con el mismo patrón de búsquedas, es justo lo que delataría un bot ante Amazon. Para que cada
# ejecución parezca una sesión de compra normal y no una tarea programada:
#  - se espera un retraso aleatorio antes de tocar nada (JITTER_MAX_MINUTES)
#  - el número de keywords y qué categorías/orden se recorren varía cada vez (ver main())
#  - solo se recorre un subconjunto rotativo de categorías por ejecución, no las 20 (ver
#    CATEGORY_GROUPS / _next_group_index)
JITTER_MAX_MINUTES = 45

# Franja horaria activa: nada de scraping de madrugada (00:00-07:59). El cron ya solo dispara
# dentro de esta franja, pero esta comprobación es un segundo cinturón de seguridad — por si el
# @reboot dispara tras un corte de luz a horas raras, o el jitter empuja el inicio fuera de rango.
ACTIVE_HOUR_START = 8   # inclusive
# 9 sep 2026, bug real encontrado: el cron SÍ tiene programada una ejecución a las 23:00 (ver
# crontab: "0 8,11,14,17,20,23 * * *"), pero con ACTIVE_HOUR_END=23 (exclusive) esa hora caía
# fuera de la franja activa y el propio script se autodescartaba cada día pensando que era un
# @reboot accidental en vez de la ejecución programada de verdad -- el ciclo de las 23:00
# llevaba sin correr nunca desde que se puso esta comprobación. Ahora 24 (exclusive), para que
# 23:xx sí cuente como franja activa; última ejecución posible pasa a ser 23:xx.
ACTIVE_HOUR_END = 24

# Las 20 categorías repartidas en 3 grupos, para que cada ejecución solo "toque" 6-7 categorías
# (unas ~10-15 búsquedas) en vez de las 20 (~30) — un golpe más pequeño y menos identificable.
# GROUP_STATE_PATH guarda qué grupo toca a continuación y rota con cada ejecución, así en 3
# ejecuciones (aprox. 1 día con el cron actual) se cubren las 20 categorías igualmente.
CATEGORY_GROUPS = [
    ['Bebés', 'Moda Hombre', 'Moda Mujer', 'Hogar', 'Juguetes', 'Tecnología', 'Mascotas'],
    ['Deporte', 'Gafas de Sol', 'Gaming', 'Música', 'Libros', 'Belleza', 'Alimentación', 'Perfumería'],
    ['Jardín', 'Oficina', 'Salud', 'Automóviles', 'Relojes'],
]
GROUP_STATE_PATH = f"{HOME}/.rebajas_group_state.json"

# Moda Hombre y Moda Mujer son las categorías que más venden (petición del usuario, 15 ago 2026)
# — se buscan en TODOS los ciclos además del grupo rotativo que toque ese turno, en vez de
# aparecer solo 1 de cada 3 ejecuciones como el resto de categorías (ver PRIORITY_CATEGORIES más
# abajo, en main()). No cambia la cadencia de avisos: el push a la app y la publicación en
# Telegram ya saltan en cada ciclo con cambios reales, sea cual sea el grupo — esto solo hace que
# más de esos ciclos traigan ofertas nuevas de estas dos categorías.
PRIORITY_CATEGORIES = ['Moda Hombre', 'Moda Mujer', 'Libros']
CAMPAIGN_PATH_CANDIDATES = ["campaign.json"]  # relativo a REPO_DIR (mismo repo que offers.json)

# Libros gratis (26 ago 2026, pedido explícito del usuario: "te dije que buscar libros gratis
# y todo eso y no tengo ninguno... sigue buscando aparte de las ofertas libros gratis").
# KEYWORDS_BY_CATEGORY['Libros'] son nombres de editorial -- eso nunca saca libros Kindle
# realmente gratis, es pura coincidencia si sale alguno. Comprobado en vivo en amazon.es (26
# ago): buscar "kindle gratis" SÍ saca libros con precio real 0,00€ y un PVP tachado real
# (p.ej. "La chica sola" — 0,00€, PVP ed. digital: 2,99€) -- exactamente lo que exige el filtro
# de descuento de scrape_keyword() (price==0 con original_price>0 real, no fabricado). Se
# añaden SIEMPRE (no sujetos al muestreo aleatorio de 1-2 keywords de KEYWORDS_PER_CATEGORY_RANGE,
# ver el bucle de main()) para que esto no dependa de la suerte del sorteo cada ciclo.
LIBROS_GRATIS_KEYWORDS = ["kindle gratis", "ebook gratis", "libro gratis kindle", "novela gratis kindle"]

# "Que esté siempre el primero" (26 ago 2026, libro de un familiar sugerido por el usuario,
# gratis con Kindle Unlimited -- ver _check_kindle_unlimited_free). Lista corta y visible a
# propósito, no escondida en ningún sitio dentro de la lógica de sugerencias -- añadir aquí un
# id de oferta es lo único que hace falta para fijarlo siempre primero en su sección (web:
# renderCatalog() en js/app.js; app: _buildCategorySections() en offers_screen.dart).
PINNED_OFFER_IDS = {"B0CTYHNVSD"}  # "Pierde el Miedo de Alquilar tu Inmueble" (edición Kindle)

# Favoritos vigilados (sesión 5 ago 2026, ver RASPI_REBAJASDIARIAS.md): la app reporta a
# Firestore, de forma anónima, qué ASINs tiene la gente en favoritos (colección
# watched_offers, ver firestore.rules). Aquí se lee esa lista para seguir comprobando el
# precio de esos productos aunque dejen de salir en las búsquedas normales por categoría y
# caduquen del catálogo público (offers.json). Los resultados van a un archivo aparte
# (watched_prices.json) para no mezclarlos con el filtro de descuento mínimo del catálogo.
WATCHED_PATH = f"{REPO_DIR}/watched_prices.json"
FIREBASE_CREDENTIALS_PATH = f"{HOME}/firebase-service-account.json"
WATCHED_LAST_REPORTED_MAX_DAYS = 20  # ignora entradas de Firestore que nadie renueva ya

# 15 sep 2026, aviso real del usuario ("le cuesta cargar y solo me salen ahora 3 tiendas", web
# sin ninguna tienda): raw.githubusercontent.com tardó 30-40s en servir offers.json (32MB) en
# vez de 2-3s -- no es un CDN de producción, sin SLA ni límites documentados, y con más usuarios
# el riesgo solo crece (ya había pasado antes, 11 sep, "no sale ninguna tienda"). Se sigue
# haciendo el commit/push a git de siempre (útil como historial), pero AHORA TAMBIÉN se sube
# offers.json a Netlify justo después -- mismo patrón que FIREBASE_CREDENTIALS_PATH: archivo
# local con el token fuera del repo, nunca en git. Si el deploy a Netlify falla, no aborta el
# ciclo (igual que el resto de pasos de resiliencia) -- la app/web siguen sirviendo la versión
# de Netlify anterior mientras tanto, no se quedan sin nada.
NETLIFY_TOKEN_PATH = f"{HOME}/netlify_token.txt"
NETLIFY_SITE_ID = "4ccf86b0-43aa-4cbe-b66c-258b773795b8"

# Push de "catálogo actualizado" (11 ago 2026, ver RASPI_REBAJASDIARIAS.md §3.3): la app se
# suscribe sola a este topic al arrancar (lib/services/push_service.dart) — mandar aquí evita
# tener que guardar/gestionar un token por dispositivo. Mismo proyecto/credenciales de Firebase
# que ya se usan arriba para Firestore.
CATALOG_UPDATES_TOPIC = "catalog_updates"
# Push de catálogo UNA vez al día (28 sep 2026, pedido explícito: "que solo mande una
# notificación de actualización de catálogo sobre las 19, no como ahora, porque la gente se
# cansa; la de alertas sí"). Antes salía en cada ciclo con cambios (hasta 6 al día). Ahora cada
# ciclo solo apunta las ofertas nuevas (queue_catalog_push) y el aviso sale una sola vez a
# partir de esta hora local (send_daily_catalog_push_if_due, llamado por sync_search_stats.py
# cada 10 min -> ~19:07, y al final de cada ciclo como respaldo). Las alertas por palabra
# clave y los avisos de precio de favoritos (topics user_<uid>) siguen saliendo en cada ciclo.
CATALOG_PUSH_HOUR = 19
CATALOG_PUSH_STATE_PATH = f"{HOME}/catalog_push_state.json"
CATALOG_PUSH_MAX_PENDING = 500
MAX_WATCHED_DIRECT_VISITS_PER_RUN = 15  # límite de visitas directas por ejecución (además de
                                         # las búsquedas normales) — cinturón de seguridad por
                                         # si algún día hay muchos favoritos vigilados a la vez

# Alertas por palabra clave (27 ago 2026, pedido explícito: "si lo que tenemos en alertas lo
# hacemos que entre dentro del ciclo de la Pi"). Hasta ahora notify_keyword_alerts() solo
# comparaba contra lo que YA salía de las búsquedas normales por categoría -- si alguien pone
# una alerta que no coincide con ningún KEYWORDS_BY_CATEGORY existente (ej. "PS5", "freidora de
# aire"), nunca se buscaba de verdad, así que casi nunca podía llegar a coincidir con nada.
# Ahora se buscan de verdad, como una categoría más ("Alertas") -- tope aparte, no sujeto al
# sorteo de 1-2 por categoría normal (aquí interesa cubrir TODAS las alertas activas, no una
# muestra), pero con límite propio para no multiplicar peticiones a Amazon sin control si un
# día hay muchas alertas distintas a la vez.
MAX_ALERT_KEYWORDS_PER_RUN = 20

# Tope de ids que se meten en el `data` de un push (28 ago 2026, ver notify_app_push()/
# notify_keyword_alerts()) -- de sobra para lo que se puede enseñar de un vistazo en la
# pantalla que abre la app al tocar la notificación, y lejos del límite de 4KB del payload
# de FCM aunque un ciclo traiga muchas ofertas nuevas de golpe.
APP_PUSH_MAX_IDS = 30

# "Sugerir una oferta" (26 ago 2026, pedido explícito del usuario: "los usuarios puedan subir
# ofertas y que si realmente es una oferta el enlace se haga de afiliado mio automatico y sino
# que no se publique" — necesita un admin, "eso lleva un admin"). Cualquier usuario logueado
# escribe una URL en Firestore (colección submissions, ver firestore.rules en
# rebajasdiarias-web); aquí, cada ciclo, se visita cada URL pendiente con el mismo Selenium ya
# abierto para el scraping normal, se comprueba el descuento real (mismo umbral que el resto
# del catálogo) y si cualifica se publica con el enlace de afiliado real — igual que cualquier
# otra oferta, mezclada en el mismo new_or_updated. Si no cualifica, NUNCA se publica; se deja
# constancia del motivo en Firestore para que el usuario que la sugirió sepa por qué.
SUBMISSIONS_MAX_PER_CYCLE = 10  # cada una es una visita real a Amazon con Selenium -- tope
                                 # para no alargar demasiado un ciclo normal en una Pi 3B
SUBMISSION_CATEGORY = "Sugerencias"  # solo como último recurso si no se puede identificar la
                                     # categoría real del producto (ver _detect_amazon_category
                                     # más abajo) -- 26 ago 2026, pedido explícito: "aparte de
                                     # lo que el usuario proponga que vaya a sugerencias que
                                     # vaya a su seccion" -- el libro debe estar en "Libros" de
                                     # verdad, "Sugerencias" pasa a ser un distintivo aparte
                                     # (offer['submitted_by'], ver más abajo), no la categoría.

# Primer nivel de las migas de pan de Amazon (#wayfinding-breadcrumbs_feature_div) -> nuestra
# taxonomía de categorías. Comprobado en vivo el 26 ago 2026 contra un caso real ("Libros" tal
# cual). Solo se usa para sugerencias de usuarios -- si no hay coincidencia clara, se cae a
# SUBMISSION_CATEGORY en vez de adivinar mal (mismo principio que el resto del proyecto: nunca
# fabricar algo que no se sabe seguro).
AMAZON_BREADCRUMB_CATEGORY_MAP = {
    "libros": "Libros",
    "electrónica": "Tecnología",
    "informática": "Tecnología",
    "videojuegos": "Gaming",
    "hogar y cocina": "Hogar",
    "bricolaje, construcción y herramientas": "Bricolaje",
    "jardín": "Jardín",
    "salud y cuidado personal": "Salud",
    "belleza": "Belleza",
    "juguetes y juegos": "Juguetes",
    "bebé": "Bebés",
    "deportes y aire libre": "Deporte",
    "coche y moto": "Automóviles",
    "alimentación y bebidas": "Alimentación",
    "instrumentos musicales": "Música",
    "oficina y papelería": "Oficina",
    "productos para mascotas": "Mascotas",
    "relojes": "Relojes",
    "equipaje": "Viajes",
}
# "Ropa, calzado y joyería" -> ambiguo sin más contexto (Moda Hombre/Mujer/Gafas de Sol...) --
# se mira el SEGUNDO nivel de la miga de pan para desambiguar en vez de adivinar a ciegas.
AMAZON_BREADCRUMB_GENDER_MAP = {
    "hombre": "Moda Hombre",
    "mujer": "Moda Mujer",
}


def _detect_amazon_category(driver):
    """Intenta identificar la categoría real del producto ya cargado en `driver` a partir de
    sus migas de pan de Amazon. Devuelve el nombre de nuestra categoría si hay una
    correspondencia razonablemente segura, o None si no (mejor no adivinar que adivinar mal).
    Nunca lanza."""
    try:
        segments = driver.execute_script(
            "var el = document.querySelector('#wayfinding-breadcrumbs_feature_div');"
            "if (!el) return null;"
            "return Array.from(el.querySelectorAll('a, .a-color-state')).map("
            "  function(n) { return n.textContent.trim(); }"
            ").filter(Boolean);"
        )
        if not segments:
            return None
        top = segments[0].strip().lower()
        if top.startswith("ropa, calzado y joyería") or top == "moda":
            for segment in segments[1:3]:
                seg_lower = segment.strip().lower()
                for keyword, category in AMAZON_BREADCRUMB_GENDER_MAP.items():
                    if keyword in seg_lower:
                        return category
            return None  # ambiguo, no se adivina
        return AMAZON_BREADCRUMB_CATEGORY_MAP.get(top)
    except Exception:
        return None
SUBMISSION_ALLOWED_HOSTS = {"amazon.es", "www.amazon.es"}  # solo Amazon en esta primera
                                                            # versión -- Leroy Merlin/Perfumería
                                                            # Comas se podrían añadir más
                                                            # adelante comprobando contra sus
                                                            # feeds de Awin en vez de scraping

# Rastro local de qué oferta viva viene de qué sugerencia aprobada -- {offer_id: doc_id} en
# submission_offers.json (mismo repo, mismo patrón que watched_prices.json). Necesario para
# "que ellos las puedan eliminar" (26 ago 2026): el usuario borra su propia sugerencia desde la
# web/app en cualquier momento (firestore.rules ya lo permite), pero borrar el documento de
# Firestore no toca offers.json solo -- este archivo es lo que le permite a la Pi, en el
# siguiente ciclo, notar que el documento ya no existe y retirar esa oferta del catálogo
# también (ver _reconcile_deleted_submissions()).
SUBMISSION_OFFERS_PATH = f"{REPO_DIR}/submission_offers.json"

# Mismas categorías y keywords que lib/categorias.json del proyecto Flutter.
# IMPORTANTE: si cambian ahí, cambiar también aquí (los nombres de categoría deben ser
# EXACTOS o la app no filtra bien). 'Todas las Ofertas' no se busca aparte, es un
# agregado de todas las demás dentro de la propia app.
KEYWORDS_BY_CATEGORY = {
    'Bebés': [
        "Chicco bebé", "Nuk bebé", "Bebeconfort", "Cybex bebé", "Jané bebé",
        "Philips Avent", "Tommee Tippee", "Pampers", "Dodot", "Suavinex",
        "Munchkin bebé", "Fisher-Price bebé",
    ],
    'Moda Hombre': [
        "zapatillas de hombre", "polos de hombre", "Lacoste de hombre",
        "converse de hombre", "Lee de hombre", "Lois de hombre",
        "bañador de hombre", "camisetas de hombre",
        "Tommy Hilfiger de hombre", "Moschino de hombre", "Scalpers de hombre",
        "G-Star de hombre", "New balance de hombre", "Puma de hombre",
        "Calvin klein de hombre", "The north face de hombre", "Reebok de hombre",
        "Nike de hombre", "Adidas de hombre", "Diesel de hombre", "Geox de hombre",
        "Pepe Jeans de hombre",
    ],
    'Moda Mujer': [
        "zapatillas de mujer", "polos de mujer", "converse de mujer",
        "Lee de mujer", "Lois de mujer", "bikini de mujer", "bañador de mujer",
        "camisetas de mujer",
        # Bolsos (23 oct 2026, el usuario: "los bolsos buenos interesan ponerlos en instagram
        # y facebook"). Antes solo había dos búsquedas que pudieran traerlos ("Tous" y
        # "bolso bimba y lola mujer") y, como de cada categoría se sortean 1-2 palabras por
        # ciclo, salían casi nunca: el catálogo tenía 9 bolsos de Amazon en total y solo 2
        # publicables. No sirve de nada priorizarlos en redes si no hay de dónde elegir, así
        # que lo que hay que ampliar es la fuente, no el ranking.
        "bolso de mujer", "bolso bandolera mujer", "bolso shopper mujer",
        "bolso bimba y lola mujer", "bolso Tous", "bolso Guess", "bolso Michael Kors",
        "bolso Desigual", "bolso Tommy Hilfiger", "mochila de mujer",
        "Tous", "Nike de mujer", "Adidas de mujer", "Tommy Hilfiger de mujer",
        "New balance de mujer", "Desigual de mujer", "Calvin klein de mujer",
        "Roxy de mujer", "Geox de mujer", "Women´secret de mujer",
        "Springfield de mujer", "Diesel de mujer", "Moschino de mujer",
        "Pepe Jeans de mujer",
    ],
    'Hogar': [
        "Philips hogar", "Bosch electrodomésticos", "Balay", "Moulinex", "Tefal",
        "Rowenta", "Cecotec", "Karcher", "Dyson", "Samsung electrodomésticos",
        "LG electrodomésticos", "Braun hogar",
    ],
    'Juguetes': [
        "LEGO", "Playmobil", "Fisher-Price", "Barbie", "Hot Wheels", "Nerf",
        "Hasbro", "Mattel", "Disney", "Pop! Funko", "Clementoni", "Famosa",
        "Bandai Namco",
    ],
    'Tecnología': [
        "Samsung tecnología", "Xiaomi", "Apple accesorios", "Sony electrónica",
        "HP portátiles", "Lenovo", "Asus", "Logitech", "JBL tecnología", "Bose",
        "Huawei", "LG tecnología",
    ],
    'Mascotas': [
        "Purina", "Royal Canin", "Hill's mascotas", "Pedigree", "Whiskas",
        "Kong perro", "Trixie mascotas", "Ferplast", "Advance mascotas",
    ],
    'Deporte': [
        "Nike deporte", "Adidas deporte", "Puma fitness", "Under Armour",
        "Reebok deporte", "New Balance running", "Salomon outdoor",
        "Asics running", "Wilson deportes", "Columbia outdoor",
    ],
    'Gafas de Sol': [
        "gafas de sol Ray-Ban", "gafas de sol hawkers", "gafas de sol Versace",
        "gafas de sol Carolina Herrera", "gafas de sol Oakley",
        "gafas de sol Guess", "gafas de sol Lacoste",
        "gafas de sol Emporio Armani", "gafas de sol Vogue",
        "gafas de sol Polaroid", "gafas de sol Prada",
    ],
    'Gaming': [
        "PS5 Sony", "Xbox Series X Microsoft", "Nintendo Switch", "Razer gaming",
        "Logitech G gaming", "HyperX gaming", "SteelSeries", "Corsair gaming",
    ],
    'Música': [
        "JBL altavoces", "Bose audio", "Sony auriculares", "Fender guitarras",
        "Yamaha música", "Marshall altavoces", "Sennheiser auriculares",
        "Shure micrófonos", "Roland pianos digitales",
    ],
    'Libros': [
        "Planeta libros", "Penguin Random House", "Alfaguara", "Anaya libros",
        "Santillana", "Salamandra libros", "SM libros", "DeBolsillo",
    ],
    'Belleza': [
        "L'Oréal", "Nivea", "Maybelline", "NYX cosmetics", "Garnier", "Revlon",
        "La Roche-Posay", "CeraVe", "Neutrogena",
    ],
    # Perfumería (26 ago 2026, pedido explícito: "en perfumeria solo salen de comas también
    # hay perfumes en amazon que están en moda") -- "perfume de hombre"/"perfume de mujer"
    # vivían en Moda Hombre/Moda Mujer, así que sus resultados se etiquetaban con esa categoría
    # en vez de "Perfumería" (que hasta ahora solo tenía productos de Perfumería Comas, ver
    # multitienda_feeds.py). Movidos aquí para que Amazon y Comas compartan categoría de
    # verdad.
    'Perfumería': [
        "perfume de hombre", "perfume de mujer", "colonia de hombre", "eau de parfum mujer",
        "Carolina Herrera perfume", "Paco Rabanne perfume", "Giorgio Armani perfume",
        "Hugo Boss perfume", "Calvin Klein perfume", "Lancôme perfume",
    ],
    'Alimentación': [
        "Nestlé", "Danone", "Central Lechera Asturiana", "Gullón galletas",
        "Cola Cao", "Lindt chocolate", "Ferrero", "Pascual",
    ],
    'Jardín': [
        "Gardena jardín", "Bosch jardín", "Black+Decker jardín", "Fiskars",
        "McCulloch", "Hozelock riego",
    ],
    'Oficina': [
        "HP impresoras", "Epson", "Canon impresoras", "BIC", "Stabilo",
        "Pilot bolígrafos", "Faber-Castell", "Leitz oficina",
    ],
    'Salud': [
        "Braun salud", "Omron tensiómetro", "Beurer", "Compeed",
        "Centrum vitaminas", "Vicks",
    ],
    # Categoria 'Viajes' quitada del todo (21 ago, peticion del usuario:
    # "que no busque mas maletas de amazon, no se venden") - eran solo
    # marcas de maletas (Samsonite, American Tourister, Delsey, Eastpak,
    # Antler, Travelite), sin ninguna venta real pese a salir a menudo con
    # descuentos altos. Las que ya estan en offers.json se iran cayendo
    # solas por antiguedad (STALE_AFTER_DAYS), no se borran a mano.
    'Automóviles': [
        "Bosch coche", "Michelin", "Osram automoción", "Philips coche", "Sparco",
        "Thule", "Continental neumáticos",
    ],
    'Relojes': [
        "Casio relojes", "Citizen relojes", "Seiko relojes", "Fossil relojes",
        "Garmin smartwatch", "Amazfit", "Michael Kors relojes", "Lotus relojes",
        "Viceroy relojes",
    ],
    # Vuelta al Cole (25 ago 2026, pedido explícito del usuario: "que vaya actualizando también
    # de vuelta al cole... y creariamos esa categoria") -- categoria ESTACIONAL, activada vía
    # campaign.json (categoryTarget, ver _active_campaign_categories) en vez de vivir en
    # CATEGORY_GROUPS/PRIORITY_CATEGORIES: mientras la campaña esté activa se refuerza en TODOS
    # los ciclos, hasta CAMPAIGN_KEYWORDS_MAX keywords de golpe (con las 18 de aquí, cubre casi
    # todas en el primer ciclo, el resto en el segundo). Al desactivar la campaña, deja de
    # buscarse y las ofertas ya encontradas se retiran solas por antigüedad
    # (STALE_AFTER_DAYS), sin dejar una categoría "fantasma" el resto del año.
    # Ampliada el mismo día (25 ago, aviso real del usuario tras ver el primer barrido: "pero
    # casi todo son mochilas debería haber más cosas") -- las 4 keywords de mochila (Safta/
    # Totto/Movom/genérica) por sí solas ya daban 12 de las 25 ofertas encontradas, el resto de
    # categoría escolar necesitaba más variedad de keywords propias para competir en las
    # búsquedas, no solo "material escolar"/"estuche escolar" genéricos. Evita solaparse
    # demasiado con 'Oficina' (BIC/Stabilo/Pilot/Faber-Castell genéricos) usando siempre el
    # matiz "escolar"/"infantil".
    'Vuelta al Cole': [
        "mochila escolar", "Safta mochila", "Totto mochila", "Movom mochila",
        "estuche escolar", "material escolar", "agenda escolar",
        "cuaderno escolar", "libreta escolar", "carpeta escolar",
        "rotuladores escolares", "lápices de colores", "calculadora científica",
        "Milan escolar", "Liderpapel", "Pelikan escolar", "Faber-Castell escolar",
        "fiambrera infantil",
    ],
}


def log(msg):
    print(f"[update_offers] {msg}", flush=True)


def deploy_offers_to_netlify():
    """Sube offers.json a Netlify justo después del commit/push a git (ver NETLIFY_TOKEN_PATH
    más arriba para el motivo). Usa el endpoint de "deploy por zip" de la API de Netlify --
    un solo POST con el zip entero como cuerpo, sin necesidad de node/netlify-cli en la Pi
    (huella mínima: solo zipfile + urllib, ya en la librería estándar). Cache-Control propio
    (5 min, igual que tenía GitHub) vía _headers -- por defecto Netlify sirve los deploys por
    API sin caché en el borde (max-age=0), lo que habría vuelto a dejar cada petición yendo al
    origen igual que el problema que se está arreglando aquí. Nunca lanza: si Netlify falla,
    la app/web siguen sirviendo el deploy anterior mientras tanto, no es peor que antes."""
    if not os.path.isfile(NETLIFY_TOKEN_PATH):
        log("aviso: no hay netlify_token.txt, se omite el deploy a Netlify.")
        return
    try:
        with open(NETLIFY_TOKEN_PATH, encoding="utf-8") as f:
            token = f.read().strip()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.write(OFFERS_PATH, arcname="offers.json")
            zf.writestr(
                "_headers",
                "/*.json\n  Cache-Control: public, max-age=300, must-revalidate\n"
                "  Access-Control-Allow-Origin: *\n",
            )
        req = urllib.request.Request(
            f"https://api.netlify.com/api/v1/sites/{NETLIFY_SITE_ID}/deploys",
            data=buf.getvalue(),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/zip",
            },
            method="POST",
        )
        # COMPROBAR LA RESPUESTA (23 oct 2026). Antes esto hacía `r.read()` y tiraba el
        # resultado, así que el log decía "realizado correctamente" pasara lo que pasara. El
        # catálogo estuvo TRES DÍAS sin publicarse -- del 20 al 23 de octubre -- y en el log
        # ponía que todo iba bien en los seis ciclos de cada día. Un error disfrazado de éxito
        # es peor que un error: nadie lo busca.
        with urllib.request.urlopen(req, timeout=120) as r:
            info = json.loads(r.read() or b"{}")
        deploy_id, estado = info.get("id"), info.get("state")
        if not deploy_id:
            raise RuntimeError(f"Netlify no devolvió id de deploy: {str(info)[:200]}")
        # El POST devuelve enseguida con el deploy "uploaded"/"processing"; hay que esperar a
        # que diga "ready" para poder afirmar que está publicado.
        for _ in range(20):
            if estado in ("ready", "error"):
                break
            time.sleep(6)
            cons = urllib.request.Request(
                f"https://api.netlify.com/api/v1/deploys/{deploy_id}",
                headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(cons, timeout=60) as r2:
                estado = (json.loads(r2.read() or b"{}")).get("state")
        if estado != "ready":
            raise RuntimeError(f"el deploy {deploy_id} se quedó en estado {estado!r}")
        log(f"Deploy a Netlify publicado y verificado (deploy {deploy_id}).")
        return True
    except Exception as e:
        # Esto NO puede pasar en silencio: mientras falle, la web, la app y los bots de redes
        # siguen leyendo el catálogo viejo, con precios que ya no existen.
        log(f"ERROR: el catálogo NO se ha publicado en Netlify: {e}")
        try:
            notify_telegram(
                "🔴 El catálogo NO se ha publicado en Netlify. La web y la app están "
                f"sirviendo precios viejos hasta que se arregle.\nMotivo: {e}")
        except Exception:
            pass
        return False


def notify_telegram(msg):
    """Manda un mensaje al Telegram del usuario. Nunca debe tumbar el script si falla (p.ej.
    sin internet en ese momento) — se registra el error en el log y se sigue sin más."""
    try:
        data = urllib.parse.urlencode({"chat_id": TELEGRAM_CHAT_ID, "text": msg}).encode()
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=15) as r:
            r.read()
    except Exception as e:
        log(f"aviso: no se pudo notificar por Telegram: {e}")


def _telegram_api(method, params, _retried=False):
    """Llama a un método cualquiera de la Bot API de Telegram. Nunca lanza: cualquier fallo de
    red/API se registra y se devuelve None, igual que notify_telegram(). Si Telegram responde
    429 (demasiadas peticiones — visto en la primera prueba en vivo del 11 ago 2026 al crear 16
    temas y mandar ~96 mensajes seguidos), espera el `retry_after` que indica la propia API y
    reintenta UNA vez antes de rendirse."""
    try:
        data = urllib.parse.urlencode(params).encode()
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/{method}"
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode())
        except Exception:
            body = {}
        retry_after = (body.get("parameters") or {}).get("retry_after", 5)
        if e.code == 429 and not _retried:
            log(f"  aviso: Telegram {method} limitado (429), espero {retry_after}s y reintento...")
            time.sleep(retry_after + 1)
            return _telegram_api(method, params, _retried=True)
        log(f"  aviso: fallo llamando a Telegram {method}: HTTP {e.code} {body}")
        return None
    except Exception as e:
        log(f"  aviso: fallo llamando a Telegram {method}: {e}")
        return None


def _html_escape(text):
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _is_standout_offer(offer):
    """Mismo criterio que 'Ofertas del día'/Flash en la app — ver
    OffersService.flashOffers/dailyDeals en lib/services/offers_service.dart. Si ese criterio
    cambia ahí, cambiarlo también aquí para que el grupo de Telegram muestre lo mismo que la app."""
    return bool(offer.get("is_flash")) or offer.get("discount_percent", 0) > TELEGRAM_DEAL_DISCOUNT_THRESHOLD


def _load_telegram_topics_state():
    try:
        with open(TELEGRAM_TOPICS_STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_telegram_topics_state(state):
    try:
        with open(TELEGRAM_TOPICS_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log(f"  aviso: no se pudo guardar el estado de temas de Telegram: {e}")


def _discount_badge(discount):
    """Cuadrito de color según lo fuerte que sea el descuento — Telegram no permite texto en
    color de verdad en captions, así que el "color" se consigue con estos emoji (a petición del
    usuario, 11 ago 2026: "que llame la atención" al entrar al grupo)."""
    if discount >= 70:
        return "🔴"
    if discount >= 60:
        return "🟠"
    return "🟡"


def _send_telegram_offer(offer, thread_id):
    """Publica un producto destacado en el tema (message_thread_id) de su categoría, con foto
    si hay imagen disponible (si sendPhoto falla, se reintenta como mensaje de texto normal)."""
    title = _html_escape(offer.get("title", ""))
    price = offer.get("price")
    original_price = offer.get("original_price")
    discount = offer.get("discount_percent", 0)
    url = offer.get("url", "")
    image = offer.get("image", "")
    header = "⚡️ CHOLLO FLASH" if offer.get("is_flash") else "🎯 OFERTA DEL DÍA"
    badge = _discount_badge(discount)
    # Precio y precio anterior tachado en la MISMA línea (no uno debajo del otro): con el emoji
    # de color delante, dos líneas seguidas no quedaban alineadas porque el tachado no lleva
    # emoji propio (visto en la primera prueba en vivo, 11 ago 2026) — en una sola línea no
    # depende de que el emoji mida igual en cada móvil.
    price_line = ""
    if isinstance(price, (int, float)):
        price_line = f"{badge} <b>{price:.2f}€</b>"
        if isinstance(original_price, (int, float)) and original_price > price:
            price_line += f"  <s>{original_price:.2f}€</s>"
        price_line += f"  (-{discount}%)"
    # Formato "tarjeta" (a petición del usuario, 11 ago 2026: que llame la atención y se vea
    # "estilo profesional"): cabecera destacada, producto, precio y por último el botón.
    # Boton real de Telegram (inline keyboard) en vez de enlace de texto enmascarado dentro
    # del caption — a petición del usuario (14 ago 2026, probado primero con las ofertas de
    # Stylevana): se ve más "de app" que un link suelto. El separador de antes ya no hace
    # falta: el botón queda visualmente aparte del texto solo, es Telegram quien lo pinta
    # debajo del mensaje.
    caption = (
        f"<b>{header}</b>\n\n"
        f"🛍 <b>{title}</b>\n\n"
        f"{price_line}"
    )
    # store_label solo existe en ofertas que no son de Amazon (multi-tienda, ver
    # multitienda_feeds.py) — si no está, es Amazon, mismo texto de siempre.
    store_label = offer.get("store_label") or "Amazon"
    reply_markup = json.dumps({
        "inline_keyboard": [[{"text": f"👉 Ver oferta en {store_label}", "url": url}]]
    })

    params = {
        "chat_id": TELEGRAM_GROUP_CHAT_ID,
        "message_thread_id": thread_id,
        "parse_mode": "HTML",
        "reply_markup": reply_markup,
    }
    if image:
        result = _telegram_api("sendPhoto", {**params, "photo": image, "caption": caption})
        if result and result.get("ok"):
            return True
        log(f"  aviso: sendPhoto falló para {offer.get('id')}, se prueba como texto")
    result = _telegram_api("sendMessage", {**params, "text": caption})
    return bool(result and result.get("ok"))


def sync_telegram_group_topics(all_offers):
    """Sincroniza el grupo público de Telegram con el catálogo actual. Antes (11 ago 2026)
    había un tema por categoría, creado en cuanto tenía alguna oferta destacada y borrado al
    quedarse sin ninguna -- a petición del usuario (31 ago 2026: "en telegram estaría bien
    dejarlo todo en una sección, eliminar todos los temas sino es un rollo para la gente") se
    simplifica a un ÚNICO tema fijo, TELEGRAM_ALL_OFFERS_CATEGORY ("Todas las Ofertas"), que ya
    existía y recibía el catálogo completo -- ahora es el único destino. Cualquier tema de
    categoría que quedara de la época anterior se borra aquí mismo la primera vez que se ve
    (autolimpieza, no hace falta un script aparte). Nunca debe tumbar el script si algo falla
    aquí."""
    try:
        state = _load_telegram_topics_state()

        # Autolimpieza de temas antiguos por categoría (todo lo que no sea el tema único de
        # ahora) -- se borran del grupo de verdad y de este estado, una sola vez por tema.
        for category in list(state):
            if category == TELEGRAM_ALL_OFFERS_CATEGORY:
                continue
            old_thread_id = (state.get(category) or {}).get("thread_id")
            if old_thread_id:
                _telegram_api(
                    "deleteForumTopic",
                    {"chat_id": TELEGRAM_GROUP_CHAT_ID, "message_thread_id": old_thread_id},
                )
                log(f"Telegram: tema antiguo '{category}' borrado (unificación en un solo tema).")
            state.pop(category, None)

        # "Todas las Ofertas": el catálogo completo, único destino ahora.
        by_category = {TELEGRAM_ALL_OFFERS_CATEGORY: list(all_offers)}

        for category in {TELEGRAM_ALL_OFFERS_CATEGORY}:
            current = by_category.get(category, [])
            current_ids = {o["id"] for o in current if o.get("id")}
            entry = state.get(category) or {}
            thread_id = entry.get("thread_id")
            posted = set(entry.get("posted", []))

            if not current:
                if thread_id:
                    _telegram_api(
                        "deleteForumTopic",
                        {"chat_id": TELEGRAM_GROUP_CHAT_ID, "message_thread_id": thread_id},
                    )
                    log(f"Telegram: tema '{category}' borrado (sin ofertas destacadas).")
                state.pop(category, None)
                continue

            if not thread_id:
                # Color estable por categoría (no aleatorio, ver TELEGRAM_TOPIC_ICON_COLORS) +
                # emoji en el propio nombre — para que se note nada más entrar al grupo (a
                # petición del usuario, 11 ago 2026).
                icon_color = TELEGRAM_TOPIC_ICON_COLORS[
                    zlib.crc32(category.encode()) % len(TELEGRAM_TOPIC_ICON_COLORS)
                ]
                result = _telegram_api(
                    "createForumTopic",
                    {
                        "chat_id": TELEGRAM_GROUP_CHAT_ID,
                        "name": f"🔥 {category}",
                        "icon_color": icon_color,
                    },
                )
                if not result or not result.get("ok"):
                    log(f"  aviso: no se pudo crear el tema de Telegram para '{category}'")
                    continue
                thread_id = result["result"]["message_thread_id"]
                posted = set()
                log(f"Telegram: tema '{category}' creado (id {thread_id}).")
                time.sleep(2.5)  # margen antes de empezar a publicar en el tema recién creado

            for offer in current:
                if not offer.get("id") or offer["id"] in posted:
                    continue
                if _send_telegram_offer(offer, thread_id):
                    posted.add(offer["id"])
                else:
                    log(f"  aviso: no se pudo publicar {offer['id']} en '{category}', se "
                        f"reintentará en la próxima ejecución")
                time.sleep(2.5)  # margen frente a los límites de la Bot API (ver _telegram_api)

            state[category] = {"thread_id": thread_id, "posted": sorted(posted & current_ids)}

        _save_telegram_topics_state(state)
    except Exception as e:
        log(f"  aviso: fallo sincronizando temas de Telegram: {e}")


def _next_group_index():
    """Lee y avanza el índice del grupo de categorías rotativo (ver CATEGORY_GROUPS).
    Se guarda en disco para que la rotación sobreviva a reinicios/cortes de luz."""
    idx = 0
    try:
        with open(GROUP_STATE_PATH, encoding="utf-8") as f:
            idx = json.load(f).get("next", 0) % len(CATEGORY_GROUPS)
    except Exception:
        idx = 0
    try:
        with open(GROUP_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump({"next": (idx + 1) % len(CATEGORY_GROUPS)}, f)
    except Exception as e:
        log(f"  aviso: no se pudo guardar el estado de rotación de grupos: {e}")
    return idx


def _active_campaign_categories():
    """campaign.json (mismo repo que offers.json, ya actualizado por el 'git pull' de main())
    -- esquema con VARIAS campañas a la vez desde el 25 ago 2026 ({"campaigns": [ {...}, {...}
    ]}), antes un único objeto: "Vuelta al Cole" y "Vuelta al Hogar" tienen fechas que se
    solapan (15 sept / 28 sept), hacía falta poder tener las dos activas de golpe. Devuelve la
    lista de categoryTarget de las campañas activas/dentro de fecha que tengan uno (storeTarget,
    como el de "Vuelta al Hogar" -> Leroy Merlin entero, no necesita refuerzo de keywords aquí:
    ese multi-tienda ya se descarga entero cada ciclo, sin búsqueda por palabra clave de por
    medio). Nunca lanza: sin campañas o con el JSON mal formado, lista vacía, sin boost."""
    for rel_path in CAMPAIGN_PATH_CANDIDATES:
        path = os.path.join(REPO_DIR, rel_path)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            campaigns = data.get("campaigns")
            if not isinstance(campaigns, list):
                return []
            now = datetime.now()
            categories = []
            for campaign in campaigns:
                if not isinstance(campaign, dict) or campaign.get("active") is not True:
                    continue
                category = campaign.get("categoryTarget")
                if not category:
                    continue
                start = campaign.get("startDate")
                end = campaign.get("endDate")
                if start and now < datetime.fromisoformat(start):
                    continue
                if end and now > datetime.fromisoformat(end) + timedelta(days=1):
                    continue
                categories.append(category)
            return categories
        except Exception as e:
            log(f"  aviso: no se pudo leer campaign.json: {e}")
            return []
    return []


def _prune_expired_campaigns():
    """Quita del array de campaign.json las campañas cuyo endDate ya pasó hace más de un día
    (mismo margen que _active_campaign_categories, por huso horario) -- pedido explícito del
    usuario tras crear la campaña de Adidas (17-20 sep 2026): "cuando termine la campaña que se
    elimine todo". Antes de esto, una campaña terminada se quedaba parada en el array para
    siempre a propósito (comentario original en campaign.json: "no hace falta quitarla del
    array", pensado para poder reactivar Vuelta al Cole/Vuelta al Hogar el año que viene) --
    ahora se borra sola. Campañas SIN endDate (abiertas) no se tocan nunca, por si acaso.
    Devuelve True si de verdad ha borrado algo, para que main() sepa si tiene que meter
    campaign.json en el commit de este ciclo. Nunca lanza: cualquier fallo aquí no debe tirar
    abajo el resto del ciclo."""
    for rel_path in CAMPAIGN_PATH_CANDIDATES:
        path = os.path.join(REPO_DIR, rel_path)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            campaigns = data.get("campaigns")
            if not isinstance(campaigns, list):
                return False
            now = datetime.now()
            kept = []
            for campaign in campaigns:
                end = campaign.get("endDate") if isinstance(campaign, dict) else None
                if end:
                    try:
                        if now > datetime.fromisoformat(end) + timedelta(days=1):
                            continue  # caducada hace más de un día -- se elimina
                    except ValueError:
                        pass
                kept.append(campaign)
            if len(kept) == len(campaigns):
                return False
            data["campaigns"] = kept
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            log(f"  campaign.json: {len(campaigns) - len(kept)} campaña(s) caducada(s) eliminada(s).")
            return True
        except Exception as e:
            log(f"  aviso: no se pudo limpiar campaign.json: {e}")
            return False
    return False


def _fetch_watched_asins():
    """Devuelve el conjunto de ASINs que alguien tiene AHORA MISMO en favoritos, según
    Firestore (colección watched_offers, cuenta anónima — ver firestore.rules y
    lib/services/favorites_watch_service.dart de la app). Devuelve None (no un conjunto
    vacío) si no se ha podido consultar Firestore en absoluto — así el resto del script sabe
    distinguir "nadie tiene nada vigilado" de "no se ha podido preguntar" y no toca
    watched_prices.json en este segundo caso. Nunca lanza: sin credenciales, sin red o
    cualquier fallo aquí no debe afectar al catálogo público."""
    if not os.path.isfile(FIREBASE_CREDENTIALS_PATH):
        return None
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore
        from google.cloud.firestore_v1.base_query import FieldFilter

        if not firebase_admin._apps:
            cred = credentials.Certificate(FIREBASE_CREDENTIALS_PATH)
            firebase_admin.initialize_app(cred)
        db = firestore.client()
        cutoff = datetime.now(timezone.utc) - timedelta(days=WATCHED_LAST_REPORTED_MAX_DAYS)
        asins = set()
        query = db.collection("watched_offers").where(filter=FieldFilter("count", ">", 0))
        for doc in query.stream():
            data = doc.to_dict() or {}
            last_reported = data.get("lastReported")
            if last_reported is not None and last_reported < cutoff:
                continue  # nadie lo ha renovado en mucho tiempo, se trata como abandonado
            asins.add(doc.id)
        return asins
    except Exception as e:
        log(f"  aviso: no se pudo consultar Firestore de favoritos vigilados: {e}")
        return None


def _fetch_alert_keywords():
    """Palabras clave que algún usuario tiene guardadas en users/{uid}.keywordAlerts (27 ago
    2026) -- se buscan de verdad cada ciclo (ver run_categories['Alertas'] en main()), no solo
    se comparan contra lo que ya salió por las categorías normales, para que una alerta que no
    coincide con ningún KEYWORDS_BY_CATEGORY existente tenga opción real de aparecer alguna vez.
    Deduplicada sin importar mayúsculas (misma palabra escrita distinto por dos usuarios cuenta
    una vez). Nunca lanza: sin credenciales, sin red o cualquier fallo aquí no debe afectar al
    resto del ciclo."""
    if not os.path.isfile(FIREBASE_CREDENTIALS_PATH):
        return []
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore

        if not firebase_admin._apps:
            cred = credentials.Certificate(FIREBASE_CREDENTIALS_PATH)
            firebase_admin.initialize_app(cred)
        db = firestore.client()
        seen_lower = set()
        keywords = []
        for doc in db.collection("users").stream():
            for kw in (doc.to_dict() or {}).get("keywordAlerts") or []:
                kw = kw.strip()
                if kw and kw.lower() not in seen_lower:
                    seen_lower.add(kw.lower())
                    keywords.append(kw)
        return keywords
    except Exception as e:
        log(f"  aviso: no se pudo consultar Firestore de alertas de usuarios: {e}")
        return []


def notify_app_push(all_offers, new_asins=None):
    """Manda un push de Firebase Cloud Messaging al topic al que se suscribe la app (ver
    lib/services/push_service.dart) — solo se llama tras un commit/push real a git, nunca en
    ciclos sin cambios (11 ago 2026, ver RASPI_REBAJASDIARIAS.md §3.3: el usuario pidió que
    avisara "cuando actualice las ofertas, para que la gente no se las pierda"). Nunca debe
    tumbar el script si falla, igual que notify_telegram().

    new_asins (28 ago 2026, hallazgo real: "si sale la notificación con 18 ofertas nuevas si
    pulso me abre el app pero no puedo ver únicamente esas ofertas") -- va en el bloque `data`
    del mensaje (nunca en `notification`, que solo admite texto) para que la app pueda abrir
    directamente una pantalla con solo esas ofertas al tocar la notificación (ver
    PushService._handleMessageTap() en push_service.dart). Se limita a las primeras
    APP_PUSH_MAX_IDS para no acercarse al límite de 4KB del payload de FCM."""
    # Log de entrada incondicional (12 ago) — el ciclo del 12 ago 08:18 no dejó
    # ningún rastro de esta función (ni éxito ni error), pese a que probado a mano
    # en la Pi con el mismo entorno (venv) funcionaba bien — con este log al menos
    # queda claro si la función llegó a entrar en algún momento, para diagnosticar
    # si vuelve a pasar.
    log("Intentando enviar push de catálogo actualizado a la app...")
    if not os.path.isfile(FIREBASE_CREDENTIALS_PATH):
        log("  aviso: no se encuentra el archivo de credenciales de Firebase, se omite el push")
        return
    try:
        import firebase_admin
        from firebase_admin import credentials, messaging

        if not firebase_admin._apps:
            cred = credentials.Certificate(FIREBASE_CREDENTIALS_PATH)
            firebase_admin.initialize_app(cred)

        flash_count = sum(1 for o in all_offers if o.get("is_flash"))
        daily_count = sum(1 for o in all_offers if (o.get("discount_percent") or 0) > 50)
        if flash_count > 0:
            body = (
                f"🔥 {flash_count} ofertas flash o con más del 50% de descuento, "
                "recién actualizadas."
            )
        elif daily_count > 0:
            body = f"📦 {daily_count} ofertas con más del 50% de descuento, recién actualizadas."
        else:
            body = f"📦 Catálogo actualizado: {len(all_offers)} ofertas activas."

        data = {}
        if new_asins:
            ids = list(new_asins)[:APP_PUSH_MAX_IDS]
            data = {"type": "catalog_update", "ids": ",".join(ids), "title": "Ofertas nuevas"}

        message = messaging.Message(
            notification=messaging.Notification(title="¡Catálogo actualizado! 🛍️", body=body),
            data=data,
            topic=CATALOG_UPDATES_TOPIC,
        )
        messaging.send(message)
        log("Push de catálogo actualizado enviado a la app.")
        return True
    except Exception as e:
        log(f"aviso: no se pudo enviar el push del catálogo a la app: {e}")
        return False


def _with_catalog_push_state(fn):
    """Lee/modifica/guarda el estado del push diario con un lock de archivo -- lo tocan
    update_offers.py, check_submissions.py y sync_search_stats.py, que pueden coincidir."""
    with open(f"{CATALOG_PUSH_STATE_PATH}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(CATALOG_PUSH_STATE_PATH, encoding="utf-8") as f:
                state = json.load(f)
        except Exception:
            state = {}
        result = fn(state)
        with open(CATALOG_PUSH_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f)
        return result


def queue_catalog_push(new_asins=None):
    """Apunta que el catálogo ha cambiado (y qué ofertas son nuevas) para el push diario de
    las CATALOG_PUSH_HOUR, en vez de mandarlo en el momento. Nunca debe tumbar el ciclo."""
    def _queue(state):
        seen = set(state.get("pending", []))
        pending = [a for a in dict.fromkeys(new_asins or []) if a not in seen]
        state["pending"] = (pending + state.get("pending", []))[:CATALOG_PUSH_MAX_PENDING]
        state["has_update"] = True
    try:
        _with_catalog_push_state(_queue)
    except Exception as e:
        log(f"aviso: no se pudo apuntar el push de catálogo pendiente: {e}")


def send_daily_catalog_push_if_due():
    """Manda el push de catálogo si ya son las CATALOG_PUSH_HOUR (hora local de la Pi, la
    misma que usa el cron), hoy no se ha mandado todavía y ha habido algún cambio desde el
    último. Lleva las ofertas nuevas acumuladas desde el último envío que sigan en el catálogo."""
    now = datetime.now()
    if now.hour < CATALOG_PUSH_HOUR:
        return
    today = now.date().isoformat()

    def _send(state):
        if state.get("last_sent") == today or not state.get("has_update"):
            return
        try:
            with open(OFFERS_PATH, encoding="utf-8") as f:
                offers = json.load(f).get("offers", [])
        except Exception as e:
            log(f"aviso: no se pudo leer offers.json para el push diario: {e}")
            return
        live_ids = {o.get("id") for o in offers}
        new_ids = [a for a in state.get("pending", []) if a in live_ids]
        if notify_app_push(offers, new_asins=new_ids):
            state.update(last_sent=today, pending=[], has_update=False)

    try:
        _with_catalog_push_state(_send)
    except Exception as e:
        log(f"aviso: no se pudo comprobar el push diario de catálogo: {e}")


# Avisos de Amazon Prime Big Deal Days (28 sep 2026, pedido explícito del usuario: cuenta atrás
# en los dos días previos + aviso de que ya está en marcha -- fechas reales confirmadas por
# fuera, 6-7 de octubre 2026). Textos EXACTOS confirmados por el usuario antes de programarlos.
# Un solo intento por fecha (estado propio en disco, mismo patrón que
# send_daily_catalog_push_if_due), llamado desde sync_search_stats.py cada 10 min -- no hace
# falta ninguna hora concreta, se manda en cuanto cambie el día local de la Pi.
PRIME_DAY_REMINDERS_STATE_PATH = f"{HOME}/.rebajas_prime_day_reminders.json"
PRIME_DAY_REMINDERS = {
    "2026-10-04": (
        "🛒 Prime Big Deal Days en 2 días",
        "6 y 7 de octubre, 48h de ofertas exclusivas Prime en Amazon. ¡Prepárate!",
    ),
    "2026-10-05": (
        "🛒 Prime Big Deal Days empieza mañana",
        "6 y 7 de octubre. No te lo pierdas.",
    ),
    "2026-10-06": (
        "🛒 ¡Ya está aquí! Prime Big Deal Days",
        "Entra ahora y descubre las mejores ofertas reales de Amazon.",
    ),
}


def send_prime_day_reminders_if_due():
    today = datetime.now().date().isoformat()
    if today not in PRIME_DAY_REMINDERS:
        return
    try:
        with open(PRIME_DAY_REMINDERS_STATE_PATH, encoding="utf-8") as f:
            state = json.load(f)
    except Exception:
        state = {}
    if state.get(today):
        return
    if not os.path.isfile(FIREBASE_CREDENTIALS_PATH):
        log("aviso: no se encuentra el archivo de credenciales de Firebase, se omite el aviso de Prime Day")
        return
    title, body = PRIME_DAY_REMINDERS[today]
    try:
        import firebase_admin
        from firebase_admin import credentials, messaging

        if not firebase_admin._apps:
            cred = credentials.Certificate(FIREBASE_CREDENTIALS_PATH)
            firebase_admin.initialize_app(cred)
        message = messaging.Message(
            notification=messaging.Notification(title=title, body=body),
            topic=CATALOG_UPDATES_TOPIC,
        )
        messaging.send(message)
        state[today] = True
        with open(PRIME_DAY_REMINDERS_STATE_PATH, "w", encoding="utf-8") as f:
            json.dump(state, f)
        log(f"Push de Prime Day ({today}) enviado.")
    except Exception as e:
        log(f"aviso: no se pudo enviar el push de Prime Day ({today}): {e}")


def notify_submitter_push(uid, offer):
    """Aviso personal al autor de una sugerencia en cuanto se publica (26 ago 2026, pedido
    explícito: "que si alguien ha publicado una oferta que salte una notificación") --
    aparte del push genérico de notify_app_push() de arriba, que es para todo el mundo. Mismo
    mecanismo de topics de Firebase Cloud Messaging que ya usa esa función, sin gestionar
    tokens por dispositivo: cada usuario logueado se suscribe solo a "user_<uid>" (ver
    PushService en la app), así que basta con mandar el mensaje a ese topic -- ni siquiera hay
    que saber en qué dispositivo está. Nunca debe tumbar _process_submissions() si falla."""
    if not os.path.isfile(FIREBASE_CREDENTIALS_PATH):
        return
    try:
        import firebase_admin
        from firebase_admin import credentials, messaging

        if not firebase_admin._apps:
            cred = credentials.Certificate(FIREBASE_CREDENTIALS_PATH)
            firebase_admin.initialize_app(cred)

        message = messaging.Message(
            notification=messaging.Notification(
                title="¡Tu oferta ya está publicada! 🎉",
                body=f"{offer['title'][:80]} — {offer['discount_percent']}% de descuento",
            ),
            topic=f"user_{uid}",
        )
        messaging.send(message)
        log(f"  push personal enviado al autor de la sugerencia ({uid}).")
    except Exception as e:
        log(f"  aviso: no se pudo enviar el push personal al autor: {e}")


def notify_favorite_price_changes(price_changes, merged):
    """Avisa por push a quien tenga la campana de precio activada en un favorito cuyo precio
    ha cambiado este ciclo, si la dirección coincide con lo que pidió ('down', 'up' o 'both')
    -- ver la campana de favoritos_page.dart y el documento users/{uid}.notifications en
    Firestore (favorites_service.dart). Hasta ahora esa preferencia se guardaba pero nada la
    leía nunca (27 ago 2026, pedido explícito del usuario tras revisar mejoras pendientes).
    Mismo mecanismo de topics que notify_submitter_push(): cada usuario logueado está
    suscrito a "user_<uid>", así que basta con mandar el mensaje a ese topic, sin gestionar
    tokens por dispositivo. Nunca debe tumbar main() si falla."""
    if not price_changes:
        return
    if not os.path.isfile(FIREBASE_CREDENTIALS_PATH):
        return
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore, messaging

        if not firebase_admin._apps:
            cred = credentials.Certificate(FIREBASE_CREDENTIALS_PATH)
            firebase_admin.initialize_app(cred)
        db = firestore.client()

        sent = 0
        for doc in db.collection("users").stream():
            data = doc.to_dict() or {}
            # Interruptor general (27 ago 2026, ver favorites_service.dart) -- apaga TODOS los
            # avisos de precio en favoritos de este usuario sin tocar las campanas puestas
            # producto a producto, que se quedan tal cual para cuando lo vuelva a activar.
            if data.get("favoriteAlertsEnabled") is False:
                continue
            notifications = data.get("notifications") or {}
            if not notifications:
                continue
            uid = doc.id
            for asin, wanted in notifications.items():
                direction = price_changes.get(asin)
                if direction is None or (wanted != "both" and wanted != direction):
                    continue
                offer = merged.get(asin)
                if offer is None:
                    continue
                emoji, verb = ("📉", "ha bajado") if direction == "down" else ("📈", "ha subido")
                try:
                    messaging.send(messaging.Message(
                        notification=messaging.Notification(
                            title=f"{emoji} Precio {verb} en un favorito",
                            body=f"{offer['title'][:80]} — ahora {offer['price']} €",
                        ),
                        # Mismo mecanismo que catalog_update/keyword_alert (28 ago 2026) --
                        # aquí siempre es una sola oferta conocida (el propio favorito).
                        data={
                            "type": "favorite_price",
                            "ids": asin,
                            "title": "Aviso de precio",
                        },
                        topic=f"user_{uid}",
                    ))
                    sent += 1
                except Exception as e:
                    log(f"  aviso: no se pudo avisar a {uid} de {asin}: {e}")
        if sent:
            log(f"  {sent} avisos de cambio de precio en favoritos enviados.")
    except Exception as e:
        log(f"  aviso: no se pudo comprobar cambios de precio en favoritos: {e}")


def notify_keyword_alerts(brand_new_asins, merged):
    """Avisa por push cuando aparece una oferta NUEVA de verdad (no vista en ningún ciclo
    anterior) cuyo título coincide con alguna palabra clave que un usuario tenga guardada en
    users/{uid}.keywordAlerts (27 ago 2026, pedido explícito: "que puedan ir agregando varias
    palabras... que les pueda avisar de varias ofertas"). Mismo mecanismo de topics que el
    resto de pushes personales -- topic "user_<uid>". Solo mira brand_new_asins (nunca lo
    re-scrapeado) para no repetir el aviso cada ciclo mientras la oferta siga viva -- una
    persona con la alerta "nike" puesta debe enterarse UNA vez por oferta nueva, no cada 3h
    mientras siga en el catálogo. Nunca debe tumbar main() si falla."""
    if not brand_new_asins:
        return
    if not os.path.isfile(FIREBASE_CREDENTIALS_PATH):
        return
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore, messaging

        if not firebase_admin._apps:
            cred = credentials.Certificate(FIREBASE_CREDENTIALS_PATH)
            firebase_admin.initialize_app(cred)
        db = firestore.client()

        new_offers = [merged[a] for a in brand_new_asins if a in merged]
        sent = 0
        for doc in db.collection("users").stream():
            data = doc.to_dict() or {}
            # Interruptor general (27 ago 2026, ver alerts_service.dart) -- apaga TODAS las
            # alertas de este usuario sin borrar las palabras guardadas, que se quedan tal cual
            # para cuando lo vuelva a activar.
            if data.get("keywordAlertsEnabled") is False:
                continue
            keywords = [k.strip().lower() for k in data.get("keywordAlerts") or [] if k.strip()]
            if not keywords:
                continue
            uid = doc.id
            matches = [
                offer for offer in new_offers
                if any(kw in offer.get("title", "").lower() for kw in keywords)
            ]
            if not matches:
                continue
            if len(matches) == 1:
                body = f"{matches[0]['title'][:80]} — {matches[0]['price']} €"
            else:
                body = f"{len(matches)} ofertas nuevas coinciden con tus alertas"
            # ids en el `data` (28 ago 2026, hallazgo real: "no tengo forma de entrar a lo que
            # me coincide, debo de poner en el buscador... debería llevar a alguna página donde
            # salgan las coincidencias") -- ver PushService._handleMessageTap() en la app.
            match_ids = [m["id"] for m in matches if m.get("id")][:APP_PUSH_MAX_IDS]
            try:
                messaging.send(messaging.Message(
                    notification=messaging.Notification(
                        title="🔔 Nueva oferta de tu alerta",
                        body=body,
                    ),
                    data={
                        "type": "keyword_alert",
                        "ids": ",".join(match_ids),
                        "title": "Coincidencias con tus alertas",
                    },
                    topic=f"user_{uid}",
                ))
                sent += 1
            except Exception as e:
                log(f"  aviso: no se pudo avisar a {uid} de sus alertas: {e}")
        if sent:
            log(f"  {sent} avisos de alertas de palabra clave enviados.")
    except Exception as e:
        log(f"  aviso: no se pudo comprobar alertas de palabra clave: {e}")


def build_driver(profile_dir=PROFILE_DIR):
    """`profile_dir` parametrizable (14 sep 2026, ver keyword_alert_search.py) -- las alertas de
    palabra clave usan un perfil de Chrome APARTE del ciclo normal (pedido explícito: "lo más
    rápido posible", que no tengan que esperar a que termine un ciclo de scraping entero, que
    puede tardar minutos) -- dos Chrome sobre el MISMO user-data-dir sí chocan entre sí, sobre
    dos distintos no hay problema. El ciclo normal sigue llamando a esta función sin pasar este
    argumento, mismo perfil de siempre."""
    options = Options()
    options.binary_location = CHROMIUM_PATH
    options.add_argument(f"--user-data-dir={profile_dir}")
    options.add_argument("--headless=new")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1024,1400")
    options.add_argument("--lang=es-ES")
    options.add_argument("--blink-settings=imagesEnabled=false")  # no gastar RAM/CPU pintando fotos
    options.add_argument("--disable-extensions")
    options.add_argument("--disable-background-networking")
    options.add_argument(
        "user-agent=Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/150.0 Safari/537.36"
    )
    # Doble bloqueo de imágenes (flag de arriba + preferencia) — en una Pi 3B con 1GB de RAM,
    # pintar las rejillas de fotos de Amazon es lo que más tardaba y acababa provocando timeouts
    # y hasta el crash del propio chromedriver. Solo necesitamos el texto (precio/título) y la
    # URL de la imagen, que sigue estando en el HTML aunque no se descargue/pinte el píxel real.
    options.add_experimental_option(
        "prefs", {"profile.managed_default_content_settings.images": 2}
    )
    options.page_load_strategy = "eager"  # no esperar a que carguen todos los subrecursos
    service = Service(CHROMEDRIVER_PATH)
    driver = webdriver.Chrome(service=service, options=options)
    driver.set_page_load_timeout(PAGE_LOAD_TIMEOUT)
    return driver


def parse_price(text):
    if not text:
        return None
    text = text.replace("\xa0", " ").strip()
    m = re.search(r"([\d.,]+)", text)
    if not m:
        return None
    num = m.group(1).replace(".", "").replace(",", ".")
    try:
        return float(num)
    except ValueError:
        return None


# Valoración con estrellas (27 ago 2026, pedido explícito del usuario: "las estrellas de
# valoración"). rating_text es el textContent del contenedor de la valoración tal cual lo
# manda _EXTRACT_CARDS_JS -- algo como "4,84,8 de 5 estrellas (125)" (el número visible +
# el texto de accesibilidad + el nº de reseñas entre paréntesis, todo junto porque se coge el
# texto plano del div contenedor entero, no de un span suelto -- más robusto que depender de
# que un selector concreto siga existiendo tal cual si Amazon cambia el marcado interno).
def parse_rating(text):
    if not text:
        return None
    # OJO: un solo `\d` en cada grupo, no `\d+` (bug real probando esto a mano, 27 ago 2026) --
    # el número visible ("4,8") va PEGADO sin espacio justo delante del texto de accesibilidad
    # ("4,8 de 5 estrellas"), ej. "4,84,8 de 5 estrellas". Con `\d+` (varios dígitos) el primer
    # grupo se comía el "8" del número visible Y el "4" del texto de accesibilidad juntos ("84"),
    # dando una valoración inventada de 84,8 en vez de 4,8. Como la nota siempre es de un dígito
    # entero (0-5) + un decimal, un solo `\d` por grupo es exacto y evita el problema.
    m = re.search(r"(\d),(\d)\s*de\s*5\s*estrellas", text)
    if not m:
        return None
    try:
        return round(float(f"{m.group(1)}.{m.group(2)}"), 1)
    except ValueError:
        return None


def parse_rating_count(text):
    if not text:
        return None
    m = re.search(r"\(([\d.,]+)\)\s*$", text.strip())
    if not m:
        return None
    try:
        return int(m.group(1).replace(".", "").replace(",", ""))
    except ValueError:
        return None


# Extrae todas las tarjetas de resultado de una vez con JS: en una Pi 3B, hacer una consulta
# Selenium por cada campo de cada tarjeta (varios find_element por tarjeta x ~60 tarjetas)
# suponía más de 2 minutos por búsqueda solo en ida-y-vuelta del protocolo WebDriver. Con un
# único execute_script se hace todo dentro del navegador y se recibe ya el resultado final.
_EXTRACT_CARDS_JS = """
return Array.from(document.querySelectorAll(
  'div[data-component-type="s-search-result"][data-asin]'
)).map(function(card) {
  function text(sel) {
    var el = card.querySelector(sel);
    return el ? el.textContent : null;
  }
  // OJO: antes era 'h2 span' (solo el primer span dentro del h2) — cuando el
  // título tiene varios spans anidados (marca en uno, resto en otro) eso
  // capturaba solo la marca ("NIKE" a secas), no el título completo. Detectado
  // el 17 ago 2026: el 56% del catálogo tenía títulos de 1-2 palabras por esto,
  // rompiendo la búsqueda de la web (buscar "zapatillas" solo encontraba 1
  // resultado real). 'h2' a secas junta el texto de todos los spans internos.
  var titleEl = card.querySelector('h2');
  var imgEl = card.querySelector('img.s-image');
  // 10 oct 2026 (pedido del usuario: "en flash solo ofertas flash, no cosas que no lo sean"):
  // se quitó ".s-coupon-highlight-color" de aquí -- ESO es un CUPÓN, no una oferta flash, y
  // colaba ofertas con cupón en la sección Flash. Solo cuenta como flash el badge real de Flash.
  var flashEl = card.querySelector("[aria-label*='Flash' i]");
  // 26 ago 2026, variante del mismo bug detectada por el usuario ("se van repitiendo las
  // ofertas muchas veces"): en ciertas tarjetas (vistas en búsquedas por marca, ej. "gafas de
  // sol Tommy Hilfiger") el propio <h2> SOLO contiene la marca de verdad, sin truncar nada --
  // "h2 a secas" ya no basta porque el resto del título ni está dentro del h2. El alt del
  // img.s-image sí trae siempre el nombre completo real del producto (Amazon lo usa para
  // accesibilidad, más fiable que el texto visible en estas tarjetas) -- se usa cuando es más
  // largo que el del h2, dejando el h2 como estaba para el resto de tarjetas donde ya es
  // completo.
  var h2Text = titleEl ? titleEl.textContent.trim() : '';
  // El alt de los resultados patrocinados empieza con "Anuncio patrocinado: " (etiqueta de
  // accesibilidad de Amazon, no parte del nombre del producto) -- se quita antes de usarlo,
  // si no se cuela tal cual en el título ("Anuncio patrocinado: Adidas Hombre Run 70S 2.0").
  var imgAlt = imgEl ? (imgEl.getAttribute('alt') || '').replace(/^Anuncio patrocinado:\s*/i, '').trim() : '';
  var title = imgAlt.length > h2Text.length ? imgAlt : h2Text;
  // Valoración (27 ago 2026): 'span.a-icon-alt' trae el texto de accesibilidad ("4,8 de 5
  // estrellas") -- se coge el texto del DIV contenedor entero (closest('div')), no solo ese
  // span, porque ahí al lado vive también el nº de reseñas entre paréntesis ("(125)"). Más
  // robusto que encadenar varios selectores concretos que Amazon podría cambiar.
  var ratingEl = card.querySelector('span.a-icon-alt');
  var ratingContainer = ratingEl ? ratingEl.closest('div') : null;
  return {
    asin: card.getAttribute('data-asin'),
    title: title || null,
    price_text: text('span.a-price span.a-offscreen'),
    original_price_text: text('span.a-price.a-text-price span.a-offscreen'),
    image: imgEl ? imgEl.getAttribute('src') : '',
    is_flash: !!flashEl,
    rating_text: ratingContainer ? ratingContainer.textContent : null
  };
});
"""


def scrape_keyword(
    driver,
    keyword,
    category,
    min_discount_percent=MIN_DISCOUNT_PERCENT,
    max_discount_percent=MAX_DISCOUNT_PERCENT,
    max_products=MAX_PRODUCTS_PER_KEYWORD,
):
    """Umbrales parametrizables (14 sep 2026, ver keyword_alert_search.py) -- las alertas de
    palabra clave usan un umbral mucho más bajo (1%, sin techo) que el resto del catálogo (30-
    80%, MIN/MAX_DISCOUNT_PERCENT de siempre): es una palabra muy concreta pedida por una
    persona en Ajustes, pedido explícito "desde 1% de descuento hasta el máximo". El ciclo
    normal del catálogo sigue llamando a esta función sin pasar estos argumentos, así que su
    comportamiento no cambia en nada."""
    url = f"https://www.amazon.es/s?k={quote_plus(keyword)}"
    results = []
    try:
        driver.get(url)
    except TimeoutException:
        # 20 sep 2026, bug real encontrado (aviso del usuario: "sale antes la información de
        # que no ha encontrado nada... voy a alertas vuelvo y lo encuentra"): esto devolvía
        # `results` (lista vacía) en vez de relanzar, así que un timeout de PÁGINA (fallo
        # transitorio real) se veía exactamente igual que "búsqueda completada, 0 resultados
        # reales" -- en el ciclo normal del catálogo eso está BIEN (saltar esta palabra y
        # seguir con la siguiente es lo correcto, con decenas de keywords por ciclo no se puede
        # reintentar cada una), pero en el buscador en vivo (keyword_alert_search.py,
        # _scrape_keyword_live_once) hacía que _scrape_keyword_live() diera el intento entero
        # por bueno sin reintentar -- un timeout puntual se convertía en "no hay nada" en vez
        # de reintentarlo como cualquier otro fallo. Relanzar en vez de devolver `results`: el
        # ciclo normal ya envuelve esta llamada en un try/except Exception amplio (ver comentario
        # de 15 sep ahí, "una palabra sola fallando... nunca debe poder tirar todo el trabajo"),
        # así que su comportamiento no cambia -- solo cambia quién ve el fallo como fallo de
        # verdad en vez de como "0 resultados" silencioso.
        log(f"  timeout cargando '{keyword}', se salta")
        raise

    time.sleep(2)
    try:
        cards_data = driver.execute_script(_EXTRACT_CARDS_JS)
    except Exception as e:
        log(f"  error extrayendo tarjetas de '{keyword}': {e}")
        return results

    for card in cards_data:
        asin = card.get("asin")
        title = (card.get("title") or "").strip()
        if not asin or not title:
            continue

        price = parse_price(card.get("price_text"))
        if price is None:
            continue

        original_price = parse_price(card.get("original_price_text"))
        if original_price is None or original_price <= price:
            continue  # sin descuento real detectable

        discount = round((original_price - price) / original_price * 100)
        if discount < min_discount_percent:
            continue
        if price > 0 and discount > max_discount_percent:
            continue  # precio de referencia poco creíble, ver MAX_DISCOUNT_PERCENT
        # price == 0 (gratis de verdad, p.ej. libro Kindle en promoción) se deja pasar aunque el
        # descuento salga en 100 — ahí no hay un precio de referencia inflado que desconfiar.

        rating_text = card.get("rating_text")
        results.append(
            {
                "id": asin,
                "title": title[:180],
                "category": category,
                "price": round(price, 2),
                "original_price": round(original_price, 2),
                "discount_percent": int(discount),
                "is_flash": bool(card.get("is_flash")),
                "image": card.get("image") or "",
                "url": f"https://www.amazon.es/dp/{asin}?tag={AFFILIATE_TAG}",
                # Valoración real de Amazon (27 ago 2026) -- None si el producto no tiene
                # todavía ninguna reseña o si Amazon no la mostró esta vez, nunca inventada.
                "rating": parse_rating(rating_text),
                "rating_count": parse_rating_count(rating_text),
            }
        )
        if len(results) >= max_products:
            break
    return results


# Extracción para una ficha de producto individual (no una página de resultados) — selectores
# distintos a _EXTRACT_CARDS_JS. Amazon cambia este marcado con cierta frecuencia (A/B tests,
# tipo de producto...), así que se prueban varios selectores alternativos por campo; si ninguno
# encuentra nada, scrape_product_page() simplemente no actualiza ese ASIN esta vez.
_EXTRACT_PRODUCT_PAGE_JS = """
function text(sel) {
  var el = document.querySelector(sel);
  return el ? el.textContent : null;
}
var titleEl = document.querySelector('#productTitle');
var imgEl = document.querySelector('#landingImage, #imgBlkFront, #main-image');
return {
  title: titleEl ? titleEl.textContent : null,
  price_text: text(
    '#corePrice_feature_div span.a-price:not(.a-text-price) span.a-offscreen, ' +
    '#corePriceDisplay_desktop_feature_div span.a-price:not(.a-text-price) span.a-offscreen, ' +
    'span.priceToPay span.a-offscreen, #price_inside_buybox'
  ),
  original_price_text: text(
    '#corePriceDisplay_desktop_feature_div span.a-price.a-text-price span.a-offscreen, ' +
    '.basisPrice span.a-offscreen, span.a-price.a-text-price span.a-offscreen'
  ),
  image: imgEl ? imgEl.getAttribute('src') : '',
  rating_text: (function() {
    var ratingEl = document.querySelector('#acrPopover span.a-icon-alt, span.a-icon-alt');
    var container = ratingEl ? ratingEl.closest('div') : null;
    return container ? container.textContent : null;
  })()
};
"""


def scrape_product_page(driver, asin):
    """Visita la ficha de UN producto en concreto (por ASIN, no por búsqueda por keyword) para
    refrescar su precio aunque ya no salga en ninguna búsqueda por categoría. A diferencia de
    scrape_keyword, NO filtra por descuento mínimo — aquí interesa el precio real tenga o no
    descuento ahora mismo, porque el objetivo es avisar de cualquier cambio a quien lo tenga en
    favoritos. Devuelve None si no se ha podido leer un precio válido (producto retirado,
    página bloqueada, cambio de HTML...); nunca lanza."""
    url = f"https://www.amazon.es/dp/{asin}"
    try:
        driver.get(url)
    except TimeoutException:
        log(f"  timeout cargando ficha de {asin}, se salta")
        return None

    time.sleep(2)
    try:
        data = driver.execute_script(_EXTRACT_PRODUCT_PAGE_JS)
    except Exception as e:
        log(f"  error extrayendo ficha de {asin}: {e}")
        return None

    title = (data.get("title") or "").strip()
    price = parse_price(data.get("price_text"))
    if not title or price is None:
        return None  # producto ya no disponible o página con un formato inesperado

    original_price = parse_price(data.get("original_price_text"))
    if original_price is None or original_price <= price:
        original_price = price  # sin descuento visible ahora mismo, pero el precio sigue interesando
    discount = round((original_price - price) / original_price * 100) if original_price > 0 else 0

    rating_text = data.get("rating_text")
    return {
        "id": asin,
        "title": title[:180],
        "price": round(price, 2),
        "original_price": round(original_price, 2),
        "discount_percent": int(discount),
        "is_flash": False,
        "image": data.get("image") or "",
        "url": f"https://www.amazon.es/dp/{asin}?tag={AFFILIATE_TAG}",
        "rating": parse_rating(rating_text),
        "rating_count": parse_rating_count(rating_text),
    }


def _fetch_pending_submissions(log):
    """Sugerencias de usuarios pendientes de revisar (colección submissions, ver
    firestore.rules en rebajasdiarias-web) -- mismo patrón de credenciales que
    _fetch_watched_asins()/notify_app_push() de abajo, MISMO archivo de credenciales
    (FIREBASE_CREDENTIALS_PATH). Nunca lanza: si Firestore no responde, se devuelve [] y este
    ciclo simplemente no revisa sugerencias, no aborta nada."""
    if not os.path.isfile(FIREBASE_CREDENTIALS_PATH):
        return []
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore
        from google.cloud.firestore_v1.base_query import FieldFilter

        if not firebase_admin._apps:
            cred = credentials.Certificate(FIREBASE_CREDENTIALS_PATH)
            firebase_admin.initialize_app(cred)
        db = firestore.client()

        query = (
            db.collection("submissions")
            .where(filter=FieldFilter("status", "==", "pending"))
            .limit(SUBMISSIONS_MAX_PER_CYCLE)
        )
        return [(doc.id, doc.to_dict() or {}) for doc in query.stream()]
    except Exception as e:
        log(f"  aviso: no se pudo consultar Firestore de sugerencias: {e}")
        return []


# Kindle Unlimited (26 ago 2026, pedido explícito: "si tienes el unlimited sí te sale gratis,
# o marcar eso... que ponga eso en la descripción"). Caso real distinto de un descuento: el
# selector de formato "Versión Kindle" de la ficha muestra "0,00€" + un icono con clase
# "a-icon-kindle-unlimited" (aria-label "Con Kindle Unlimited") cuando el libro está incluido
# en la suscripción -- NUNCA un precio tachado real para el comprador normal (ver
# #corePrice_feature_div, que sigue mostrando el precio de venta de siempre). Por eso nunca se
# trata como un descuento fabricado: se marca con su propio campo honesto
# (kindle_unlimited=True) para que la web/app lo etiqueten como "Gratis con Kindle Unlimited"
# en vez de "Gratis" a secas. HTML real inspeccionado en la Pi (26 ago) antes de escribir
# esto -- el icono es un <i> aparte, NO texto dentro de .slot-price (intento anterior fallaba
# por buscar la palabra "kindleunlimited" como texto, que no existe en ningún sitio del DOM).
_EXTRACT_KINDLE_SWATCH_JS = """
var swatch = document.querySelector('#tmm-grid-swatch-KINDLE');
if (!swatch) return null;
var priceEl = swatch.querySelector('.slot-price');
var kuIcon = swatch.querySelector('.a-icon-kindle-unlimited, [aria-label*="Kindle Unlimited"]');
var link = swatch.querySelector('a[href*="/dp/"]');
var m = link ? link.getAttribute('href').match(/\\/dp\\/([A-Za-z0-9]{10})/) : null;
return {
  priceText: priceEl ? priceEl.textContent.replace(/\\s+/g, ' ').trim() : null,
  isKindleUnlimited: !!kuIcon,
  kindleAsin: m ? m[1] : null
};
"""


def _check_kindle_unlimited_free(driver):
    """Si la ficha ya cargada en `driver` es un libro incluido gratis con Kindle Unlimited
    (0,00€ + icono de Kindle Unlimited en el selector de formato), devuelve el ASIN de la
    EDICIÓN KINDLE concreta (puede ser distinto del ASIN de la URL sugerida, p.ej. si se
    sugirió la tapa blanda -- el enlace de afiliado final debe llevar a la edición que de
    verdad es gratis, no a la de tapa dura/blanda de pago). None si no aplica. Nunca lanza."""
    try:
        data = driver.execute_script(_EXTRACT_KINDLE_SWATCH_JS)
        if not data or not data.get("priceText"):
            return None
        if data.get("isKindleUnlimited") and "0,00" in data["priceText"]:
            return data.get("kindleAsin")
        return None
    except Exception:
        return None


def _build_kindle_unlimited_offer(driver, asin, kindle_asin):
    """Construye la oferta de un libro Kindle Unlimited cuando scrape_product_page() no ha
    podido sacar título/precio del buybox principal (visto en real, 26 ago 2026: pasa cuando la
    página no trae ningún formato preseleccionado). Reutiliza la misma extracción de
    título/imagen de _EXTRACT_PRODUCT_PAGE_JS -- la página ya está cargada, no hace falta
    volver a navegar. Devuelve None si ni siquiera el título se puede sacar."""
    try:
        data = driver.execute_script(_EXTRACT_PRODUCT_PAGE_JS)
    except Exception:
        return None
    title = (data.get("title") or "").strip() if data else ""
    if not title:
        return None
    offer_id = f"{asin}_ku" if kindle_asin == asin else kindle_asin
    return {
        "id": offer_id,
        "title": title[:180],
        "category": _detect_amazon_category(driver) or SUBMISSION_CATEGORY,
        "price": 0.0,
        "original_price": 0.0,
        "discount_percent": 0,
        "is_flash": False,
        "image": (data.get("image") or ""),
        "url": f"https://www.amazon.es/dp/{kindle_asin}?tag={AFFILIATE_TAG}",
        "kindle_unlimited": True,
        "pinned": offer_id in PINNED_OFFER_IDS,
    }


def _resolve_submission(driver, url):
    """Comprueba si una URL sugerida por un usuario es una oferta real publicable. Reutiliza la
    misma extracción que scrape_product_page() (favoritos vigilados), pero a diferencia de esa
    SÍ exige el mismo umbral de descuento que el resto del catálogo (30-80%) -- aquí el objetivo
    es publicar solo ofertas reales, no vigilar un precio tenga o no descuento. Nunca lanza:
    devuelve (oferta, None) si cualifica, o (None, motivo) si se rechaza -- el motivo se guarda
    en Firestore para que quien la sugirió sepa por qué."""
    try:
        parsed = urllib.parse.urlparse((url or "").strip())
    except Exception:
        return None, "la URL no es válida"
    host = (parsed.hostname or "").lower()
    if host not in SUBMISSION_ALLOWED_HOSTS:
        return None, "de momento solo se admiten enlaces de productos de amazon.es"

    m = re.search(r"/(?:dp|gp/product)/([A-Za-z0-9]{10})", parsed.path)
    if not m:
        m = re.search(r"[?&]asin=([A-Za-z0-9]{10})", url, re.IGNORECASE)
    if not m:
        return None, ("no se ha podido identificar el producto en la URL -- usa el enlace "
                       "directo del producto (amazon.es/dp/XXXXXXXXXX)")
    asin = m.group(1).upper()

    result = scrape_product_page(driver, asin)
    if result is None:
        # Antes de rechazar del todo: la página SÍ se ha cargado (scrape_product_page navega
        # primero y solo devuelve None si no consigue extraer título+precio del buybox
        # principal después) -- se puede seguir intentando el camino de Kindle Unlimited, que
        # lee un selector totalmente distinto (el swatch de formato, no el buybox) y puede
        # funcionar aunque el buybox no dé nada útil (visto en real, 26 ago 2026: un libro sin
        # ningún formato preseleccionado no rellena el buybox principal, pero el swatch de
        # Kindle sí muestra su precio).
        kindle_asin = _check_kindle_unlimited_free(driver)
        if kindle_asin:
            offer = _build_kindle_unlimited_offer(driver, asin, kindle_asin)
            if offer:
                return offer, None
        return None, ("no se ha podido comprobar el precio ahora mismo (producto no "
                       "disponible, o página con un formato inesperado)")

    price = result["price"]
    original_price = result["original_price"]
    if original_price <= price:
        # Antes de rechazar del todo: ¿es un libro incluido gratis con Kindle Unlimited? Caso
        # real distinto de un descuento (ver _check_kindle_unlimited_free arriba) -- se publica
        # igual, pero SIN fabricar ningún % de descuento, marcado con su propio campo honesto.
        kindle_asin = _check_kindle_unlimited_free(driver)
        if kindle_asin:
            offer = dict(result)
            offer["id"] = f"{asin}_ku" if kindle_asin == asin else kindle_asin
            offer["url"] = f"https://www.amazon.es/dp/{kindle_asin}?tag={AFFILIATE_TAG}"
            offer["price"] = 0.0
            offer["original_price"] = 0.0
            offer["discount_percent"] = 0
            offer["category"] = _detect_amazon_category(driver) or SUBMISSION_CATEGORY
            offer["kindle_unlimited"] = True
            offer["pinned"] = offer["id"] in PINNED_OFFER_IDS
            return offer, None
        return None, "no tiene ningún descuento real ahora mismo"
    discount = round((original_price - price) / original_price * 100)
    if discount < MIN_DISCOUNT_PERCENT:
        return None, (f"el descuento real es de solo un {discount}% (hace falta al menos "
                       f"{MIN_DISCOUNT_PERCENT}%)")
    if price > 0 and discount > MAX_DISCOUNT_PERCENT:
        return None, "el descuento calculado no parece creíble (precio de referencia inflado)"

    offer = dict(result)
    # 26 ago 2026, pedido explícito ("aparte de lo que el usuario proponga que vaya a
    # sugerencias que vaya a su seccion"): categoría real detectada de las migas de pan de
    # Amazon si es posible (ver _detect_amazon_category) -- "Sugerencias" ahora es solo el
    # último recurso, no la categoría de todo lo aprobado por este camino. Lo que SÍ distingue
    # siempre una sugerencia del resto del catálogo es offer['submitted_by'] (ver más abajo),
    # que ya se usa para la sección transversal "Sugerencias de usuarios" en la web/app.
    offer["category"] = _detect_amazon_category(driver) or SUBMISSION_CATEGORY
    offer["discount_percent"] = int(discount)
    offer["pinned"] = offer["id"] in PINNED_OFFER_IDS
    return offer, None


def _load_submission_offers():
    try:
        with open(SUBMISSION_OFFERS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_submission_offers(mapping):
    try:
        with open(SUBMISSION_OFFERS_PATH, "w", encoding="utf-8") as f:
            json.dump(mapping, f, ensure_ascii=False, indent=2)
    except Exception:
        pass  # no crítico -- en el peor caso, se reintenta la próxima vez que haya cambios


def _process_submissions(driver, log):
    """Revisa las sugerencias de usuarios pendientes este ciclo y actualiza su estado en
    Firestore (approved/rejected + motivo). Devuelve un dict {id: oferta} con las aprobadas,
    listo para mezclarse en new_or_updated como cualquier otra fuente. Se llama DENTRO del
    mismo try/except que ya protege el resto del scraping de Amazon en main() -- un fallo aquí
    no debe impedir que el ciclo normal termine bien."""
    pending = _fetch_pending_submissions(log)
    if not pending:
        return {}
    log(f"{len(pending)} sugerencia(s) de usuarios pendientes de revisar...")

    from firebase_admin import firestore
    db = firestore.client()
    submission_offers = _load_submission_offers()

    approved = {}
    changed = False
    for doc_id, data in pending:
        url = (data.get("url") or "").strip()
        offer, reason = _resolve_submission(driver, url)
        try:
            if offer:
                # "Que se vea el usuario que lo ha publicado" (26 ago 2026): solo el primer
                # nombre, nunca el correo ni el nombre completo en una tarjeta pública -- el
                # correo/nombre completo solo lo ve el propio usuario (Mis sugerencias) y el
                # administrador (panel), nunca el resto del catálogo.
                display_name = (data.get("submittedByName") or "").strip()
                offer["submitted_by"] = display_name.split()[0] if display_name else None

                # Campos denormalizados (título/precio/imagen) además de status/offerId: para
                # que "mis sugerencias" en el perfil de web/app pueda pintar una tarjeta con
                # información real sin tener que ir a buscarla aparte en offers.json (26 ago
                # 2026, pedido explícito: "que se vea en el perfil de cada uno las ofertas
                # subidas").
                db.collection("submissions").document(doc_id).update({
                    "status": "approved",
                    "offerId": offer["id"],
                    "title": offer["title"],
                    "price": offer["price"],
                    "originalPrice": offer["original_price"],
                    "discountPercent": offer["discount_percent"],
                    "image": offer["image"],
                    "reviewedAt": firestore.SERVER_TIMESTAMP,
                })
                log(f"  sugerencia aprobada: {offer['title'][:60]!r} ({offer['discount_percent']}%)")
                approved[offer["id"]] = offer
                submission_offers[offer["id"]] = doc_id
                changed = True

                # Insignia de nivel + perfil público de "cazador" (28 ago 2026, idea de un
                # análisis de estrategia que le gustó al usuario): contador y últimas ofertas
                # aprobadas por usuario, en su propia colección (hunter_stats) para no tocar
                # el documento privado de users/{uid} ni exponer submissions (tiene el email).
                # recentApproved se mantiene a mano (leer-modificar-escribir) porque Firestore
                # no tiene un "array tope N" nativo -- arrayUnion crecería sin límite. Nunca
                # debe poder tumbar la aprobación en sí (ya hecha arriba) si falla.
                submitted_by_for_stats = data.get("submittedBy")
                if submitted_by_for_stats:
                    try:
                        stats_ref = db.collection("hunter_stats").document(submitted_by_for_stats)
                        entry = {
                            "offerId": offer["id"],
                            "title": offer["title"],
                            "price": offer["price"],
                            "originalPrice": offer["original_price"],
                            "discountPercent": offer["discount_percent"],
                            "image": offer["image"],
                        }
                        snap = stats_ref.get()
                        recent = (snap.to_dict() or {}).get("recentApproved", []) if snap.exists else []
                        recent = [entry] + [r for r in recent if r.get("offerId") != entry["offerId"]]
                        stats_ref.set(
                            {
                                "approvedCount": firestore.Increment(1),
                                "recentApproved": recent[:10],
                            },
                            merge=True,
                        )
                    except Exception as e:
                        log(f"  aviso: no se pudo actualizar hunter_stats de {submitted_by_for_stats}: {e}")

                # "Que si alguien ha publicado una oferta que salte una notificación" (26 ago
                # 2026): aviso personal al autor, aparte del push genérico de "catálogo
                # actualizado" -- nunca debe poder tumbar la aprobación en sí (ya hecha arriba)
                # si falla.
                submitted_by_uid = data.get("submittedBy")
                if submitted_by_uid:
                    notify_submitter_push(submitted_by_uid, offer)
            else:
                db.collection("submissions").document(doc_id).update({
                    "status": "rejected",
                    "reason": reason,
                    "reviewedAt": firestore.SERVER_TIMESTAMP,
                })
                log(f"  sugerencia rechazada ({url}): {reason}")
        except Exception as e:
            log(f"  aviso: no se pudo actualizar el estado de la sugerencia {doc_id}: {e}")
        time.sleep(random.uniform(*INTER_SEARCH_DELAY_RANGE))  # mismo respeto de ritmo que el resto

    if changed:
        _save_submission_offers(submission_offers)
    return approved


def _reconcile_deleted_submissions(log):
    """'Que ellos las puedan eliminar' (26 ago 2026): el usuario puede borrar su propia
    sugerencia desde la web/app en cualquier momento (firestore.rules ya lo permite
    directamente, sin pasar por la Pi). Si esa sugerencia ya estaba aprobada y viva en el
    catálogo, el borrado del documento de Firestore por sí solo no la retira de offers.json --
    aquí es donde se nota: para cada oferta que sepamos que viene de una sugerencia
    (submission_offers.json), se comprueba si su documento sigue existiendo en Firestore; si ya
    no existe, se devuelve su id para que main() la retire del catálogo en este mismo ciclo.
    Nunca lanza -- si Firestore no responde, no se retira nada esta vez (más seguro que
    arriesgarse a borrar de más por un fallo de red)."""
    submission_offers = _load_submission_offers()
    if not submission_offers:
        return set()
    if not os.path.isfile(FIREBASE_CREDENTIALS_PATH):
        return set()
    try:
        import firebase_admin
        from firebase_admin import credentials, firestore

        if not firebase_admin._apps:
            cred = credentials.Certificate(FIREBASE_CREDENTIALS_PATH)
            firebase_admin.initialize_app(cred)
        db = firestore.client()

        to_remove = set()
        remaining = dict(submission_offers)
        for offer_id, doc_id in submission_offers.items():
            try:
                if not db.collection("submissions").document(doc_id).get().exists:
                    to_remove.add(offer_id)
                    remaining.pop(offer_id, None)
            except Exception as e:
                log(f"  aviso: no se pudo comprobar la sugerencia {doc_id} de la oferta "
                    f"{offer_id}: {e}")

        if to_remove:
            log(f"{len(to_remove)} oferta(s) sugerida(s) retirada(s) por su propio autor: "
                f"{', '.join(sorted(to_remove))}")
            _save_submission_offers(remaining)
        return to_remove
    except Exception as e:
        log(f"  aviso: no se pudo comprobar sugerencias borradas: {e}")
        return set()


def diversify_order(offers):
    """Reordena el catálogo (nunca elimina nada) para que ninguna categoría
    lo domine visualmente en Flash/Ofertas del día — bug real reportado por
    el usuario ("siempre me salen las maletas/el ColaCao"): esos productos
    llevan varios ciclos con el mismo descuento activo, y como la app/web
    simplemente pintan la lista en el orden del JSON, siempre salían primero.

    Se hace aquí (en la Pi) y no solo en la app, para que el arreglo llegue
    a todo el mundo en el próximo ciclo del cron sin depender de que nadie
    actualice la app en Google Play ni de un redeploy de la web.

    Dentro de cada categoría se conserva "más reciente primero" (first_seen
    descendente, mismo criterio que ya usan la app y la web: al volver a
    abrir la app, lo primero que se ve son cosas nuevas — lo viejo ya se
    vio antes, importa menos), y luego se entrelazan las categorías en
    orden aleatorio (round-robin) para que dos ofertas seguidas casi nunca
    sean de la misma categoría.
    """
    by_category = {}
    for offer in offers:
        by_category.setdefault(offer.get("category", "Otros"), []).append(offer)
    for group in by_category.values():
        group.sort(key=lambda o: o.get("first_seen", ""), reverse=True)

    categories = list(by_category.keys())
    random.shuffle(categories)

    result = []
    while categories:
        for category in list(categories):
            group = by_category[category]
            result.append(group.pop(0))
            if not group:
                categories.remove(category)
    return result


def _checkpoint_progress(existing_offers, new_or_updated):
    """15 sep 2026, pedido explícito del usuario tras varios colapsos reales de la Pi: 'que no
    empiece el ciclo otra vez sino que empiece por donde se ha quedado'. Reconstruir la posición
    EXACTA (qué palabra tocaba a continuación) rompería el sorteo aleatorio de categorías/
    palabras que es parte del diseño (variedad real entre ejecuciones, ver randint/sample más
    arriba) -- en vez de eso, este checkpoint hace algo más simple con el mismo efecto
    práctico: escribe a disco lo ya encontrado EN ESTE CICLO hasta ahora, sin esperar al final.
    Si la Pi se cae a mitad, ese trabajo no se pierde del todo -- el próximo ciclo (aunque sea
    uno nuevo, con su propio sorteo) parte de un catálogo que ya incluye este progreso, en vez
    de tener que volver a encontrarlo de cero. Escritura atómica (fichero temporal + os.replace)
    para no dejar offers.json a medio escribir si el proceso muere justo en mitad de este
    guardado. Sin commit/push a git aquí -- eso sigue siendo solo al final del ciclo completo,
    para no llenar el historial de commits intermedios ni competir con el candado de git que ya
    usan check_submissions.py y el resto."""
    if not new_or_updated:
        return
    try:
        merged = dict(existing_offers)
        merged.update(new_or_updated)
        checkpoint = {
            "updated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "affiliate_tag": AFFILIATE_TAG,
            "offers": diversify_order(list(merged.values())),
        }
        tmp_path = f"{OFFERS_PATH}.checkpoint-tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(checkpoint, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, OFFERS_PATH)
        log(f"  progreso guardado a disco ({len(new_or_updated)} nuevas/actualizadas hasta "
            f"ahora) por si la Pi se cae a mitad de ciclo")
    except Exception as e:
        log(f"  aviso: no se pudo guardar el progreso intermedio: {e}")


def refresh_amazon_offers(merged, now_iso, log):
    """Revalida con GetItems (amazon_paapi.get_items(), hasta 10 ASIN por llamada) el precio
    real de TODAS las ofertas de Amazon que ya están en `merged` -- antes solo se reconfirmaban
    si el muestreo aleatorio de keywords de ese ciclo las volvía a tocar (ver
    KEYWORDS_PER_CATEGORY_RANGE/CATEGORY_GROUPS), podían pasar casi los 2 días de
    STALE_AFTER_DAYS sin revisarse. Pedido explícito del usuario (1 oct 2026): "muchas veces no
    me coincide en los precios cuando entro en amazon, como si hubiesen caducado". Se llama ANTES
    de reconstruir watched_prices.json para que los favoritos vigilados también lleven el precio
    recién confirmado. Nunca lanza ni aborta el ciclo: si la API no está disponible, se deja el
    catálogo de Amazon tal cual estaba."""
    amazon_ids = [k for k, o in merged.items() if "amazon.es/dp/" in (o.get("url") or "")]
    if not amazon_ids:
        return
    result = paapi.get_items(amazon_ids)
    if result is None:
        log(f"[amazon-refresh] Creators API no disponible este ciclo, se deja tal cual el "
            f"precio de los {len(amazon_ids)} productos de Amazon del catálogo.")
        return
    raw_items, failed_asins = result

    # REINTENTOS CON PAUSA CRECIENTE (23 oct 2026). Sin esto el log decía, ciclo tras ciclo,
    # "1162 ASIN revalidados (650 sin comprobar por fallo de red/API)": el 56% del catálogo
    # NO se estaba revisando. No es un fallo de red, es la API de Amazon devolviendo 429 al
    # recibir ~116 llamadas seguidas. El mismo arreglo en price_watch.py bajó los fallos de
    # 633 a 0, así que aquí debería pasar lo mismo.
    #
    # Importa más de lo que parece: un ASIN que falla se queda con el precio viejo, y es
    # exactamente de ahí de donde salen los precios que no coinciden con Amazon.
    for espera in (30, 60, 120):
        if not failed_asins:
            break
        log(f"[amazon-refresh] {len(failed_asins)} sin comprobar; reintento en {espera}s")
        time.sleep(espera)
        res2 = paapi.get_items(sorted(failed_asins))
        if res2 is None:
            break
        mas_items, fallan_aun = res2
        raw_items.extend(mas_items)
        if len(fallan_aun) >= len(failed_asins):
            # No mejora: la API está limitando de verdad e insistir solo lo empeora.
            failed_asins = fallan_aun
            break
        failed_asins = fallan_aun
    fresh_by_asin = {o["id"]: o for o in paapi.offers_from_items(raw_items)}
    updated = removed = 0
    # CADUCIDAD DE LO NO COMPROBADO (20 oct 2026) ------------------------------------------
    # Medido con una muestra de 120 ofertas vivas: el 90% tenia el precio exacto, pero habia
    # casos como unas gafas Moschino anunciadas a 24,38 € que en Amazon costaban 97,47 €.
    # Cuatro veces el precio. Quien pulsa eso no es que no compre: es que no vuelve, y lo unico
    # que vendemos es que se nos pueda creer.
    #
    # La causa no es que actualicemos mal -- cuando la API contesta, el precio nuevo manda. Es
    # que cada ciclo ~700 ASIN se quedan SIN COMPROBAR por fallos de red (el log lo dice: "708
    # sin comprobar"), y hasta ahora esos se quedaban con su precio viejo para siempre. Un
    # producto que falle la revalidacion muchas veces seguidas puede llevar semanas mintiendo.
    #
    # Ahora se les apunta desde cuando no se comprueban y, pasados DIAS_SIN_COMPROBAR, se
    # retiran. Mejor una oferta de menos que una oferta falsa.
    DIAS_SIN_COMPROBAR = 3
    caducadas_sin_comprobar = 0
    for asin in amazon_ids:
        if asin in failed_asins:
            o = merged.get(asin)
            if o is not None:
                desde = o.get("unchecked_since")
                if not desde:
                    o["unchecked_since"] = now_iso
                else:
                    try:
                        dias = (datetime.fromisoformat(now_iso) - datetime.fromisoformat(desde)).days
                    except Exception:
                        dias = 0
                    if dias >= DIAS_SIN_COMPROBAR:
                        del merged[asin]
                        caducadas_sin_comprobar += 1
            continue  # lote con fallo de red/API -- se deja como estaba, no es "ya no existe"
        fresh = fresh_by_asin.get(asin)
        if fresh is None:
            # Comprobado de verdad y Amazon no lo devuelve: descatalogado, sin stock o el
            # descuento real ya no llega al mínimo -- se retira ya, no hace falta esperar a
            # STALE_AFTER_DAYS para algo que ya sabemos que no vale.
            del merged[asin]
            removed += 1
            continue
        o = merged[asin]
        o.pop("unchecked_since", None)   # comprobada de verdad: se le quita la cuenta atras
        if o.get("price") != fresh["price"] or o.get("discount_percent") != fresh["discount_percent"]:
            o["price"] = fresh["price"]
            o["original_price"] = fresh["original_price"]
            o["discount_percent"] = fresh["discount_percent"]
            updated += 1
        o["last_seen"] = now_iso  # confirmado de verdad ahora mismo, aunque no lo tocara ninguna keyword
    log(f"[amazon-refresh] {len(amazon_ids)} ASIN de Amazon revalidados con GetItems "
        f"({len(failed_asins)} sin comprobar por fallo de red/API): {updated} con precio "
        f"actualizado, {removed} retiradas (descatalogadas, sin stock o ya sin 30-80% real), "
        f"{caducadas_sin_comprobar} retiradas por llevar {DIAS_SIN_COMPROBAR}+ dias sin poder comprobarse.")



# --- Ofertas Flash reales de Amazon (11 oct 2026) -------------------------------------------
# El scraper normal (por keyword/categoria) casi no pilla flash. Las flash de verdad estan en la
# pagina "Ofertas por tiempo limitado" de Amazon (amazon.es/deals). De ahi sacamos los ASIN y la
# API (GetItems -> dealDetails.endTime) confirma cuales son flash reales y hasta cuando. Perfil
# de Chrome APARTE para no competir con el ciclo normal.
AMAZON_DEALS_URL = "https://www.amazon.es/deals"
AMAZON_DEALS_PROFILE_DIR = f"{HOME}/.rebajas_chrome_profile_deals"
FLASH_MAX_HOURS = 168         # 7 dias: seccion siempre con flash reales con cuenta atras; la app las ordena por la que antes acaba (mas urgente arriba)
FLASH_MIN_DISCOUNT = 30       # productos buenos: solo flash con 30%+ de descuento real

# categoria por palabras del titulo (las deals de Amazon suelen ser electronica/hogar); solo se
# usa para que la oferta caiga en una categoria razonable al EXPLORAR POR CATEGORIA -- la seccion
# Flash en si va mezclada, sin categorias.
_FLASH_CAT_KEYWORDS = [
    ("Gaming", ["playstation", "ps5", "xbox", "nintendo", "switch", "mando gaming", "gaming",
        "videojuego"]),
    ("Hogar", ["cafetera", "freidora", "aspirador", "robot aspirador", "batidora", "plancha",
        "calefactor", "ventilador", "sarten", "olla", "colchon", "sabanas", "almohada",
        "nespresso", "licuadora", "tostadora", "microondas", "humidificador", "purificador",
        "mopa", "cecotec", "rowenta", "moulinex", "freidora de aire"]),
    ("Belleza", ["perfume", "colonia", "crema facial", "maquillaje", "secador", "depiladora",
        "cepillo dental", "oral-b", "maquinilla", "alisador"]),
    ("Juguetes", ["lego", "playmobil", "nerf", "barbie", "muneca", "hot wheels", "funko",
        "juguete"]),
    ("Deporte", ["bicicleta", "mancuerna", "fitness", "cinta de correr", "yoga", "patinete"]),
    ("Bricolaje", ["taladro", "atornillador", "herramienta", "bosch professional",
        "black+decker", "lijadora"]),
    ("Tecnología", ["fire tv", "echo", "alexa", "kindle", "tablet", "portatil", "laptop", "ssd",
        "disco duro", "raton", "teclado", "monitor", "auricular", "airpods", "cascos", "router",
        "movil", "smartphone", "cargador", "powerbank", "altavoz", "bluetooth", "webcam",
        "impresora", "proyector", "smartwatch", "reloj intelig", "televisor", " tv ", "ring ",
        "ipad", "usb", "gpu", "procesador", "memoria ram", "ssd", "camara", "camara"]),
]


def _flash_guess_category(title):
    t = (title or "").lower()
    for cat, kws in _FLASH_CAT_KEYWORDS:
        if any(k in t for k in kws):
            return cat
    return "Tecnología"  # la mayoria de las deals de Amazon son electronica


def _get_items_throttled(asins, pause=1.1):
    """Como paapi.get_items pero con PAUSA entre lotes de 10 -> no satura la API (si se mandan
    150 de golpe, Amazon corta la mitad por rate limit y perdemos flash). Devuelve lista de items
    crudos. Solo para el paso de flash; el get_items normal del ciclo no se toca. Nunca lanza."""
    out = []
    try:
        creds = paapi._load_credentials()
        if not creds:
            return out
        token = paapi._get_access_token(creds["client_id"], creds["client_secret"])
        if not token:
            return out
        for i in range(0, len(asins), 10):
            r = paapi._get_items_once(asins[i:i + 10], creds, token)
            if r:
                out.extend(r)
            time.sleep(pause)
    except Exception as e:
        log(f"  aviso: fallo en _get_items_throttled: {e}")
    return out


def scrape_amazon_deal_asins(max_scrolls=60):
    """Scrapea la pagina de Ofertas por tiempo limitado de Amazon y devuelve una lista de ASIN
    (sin repetir, en orden). Scrollea hasta que dejan de aparecer nuevos (o max_scrolls) para
    pillar TODA la pagina, no solo lo de arriba. Perfil de Chrome APARTE. Nunca lanza -> []."""
    driver = None
    try:
        driver = build_driver(profile_dir=AMAZON_DEALS_PROFILE_DIR)
        driver.get(AMAZON_DEALS_URL)
        time.sleep(5)
        asins = []
        seen = set()

        def _harvest():
            for a in re.findall(r"/dp/([A-Z0-9]{10})", driver.page_source):
                if a not in seen:
                    seen.add(a)
                    asins.append(a)

        stale = 0
        for _ in range(max_scrolls):
            _harvest()
            before = len(seen)
            driver.execute_script("window.scrollBy(0, 3000);")
            time.sleep(1.4)
            _harvest()
            if len(seen) == before:
                stale += 1
                if stale >= 5:
                    break
            else:
                stale = 0
        return asins
    except Exception as e:
        log(f"  aviso: no se pudo scrapear la pagina de deals de Amazon: {e}")
        return []
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass


def main():
    log("=== Inicio ===")

    # Ver SCRAPE_LOCK_PATH: lo primero de todo, antes incluso del jitter -- si otro ciclo ya
    # está scrapeando (o legítimamente pausado a mitad), este se sale ya mismo. _scrape_lock_file
    # se queda abierto a propósito durante toda la ejecución (no se cierra a mano): el candado
    # vive mientras viva el descriptor, y el propio proceso lo libera solo al terminar, igual que
    # REPO_LOCK_PATH más abajo.
    _scrape_lock_file = open(SCRAPE_LOCK_PATH, "w")
    try:
        fcntl.flock(_scrape_lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("Ya hay un ciclo de scraping en marcha (o pausado a medias) -- se sale sin arrancar "
            "Chrome por encima, para no competir por RAM/CPU. Ya tocará en el próximo cron.")
        return

    jitter = random.uniform(0, JITTER_MAX_MINUTES * 60)
    log(f"Esperando {round(jitter / 60, 1)} min antes de empezar (para no disparar siempre "
        f"justo a la hora en punto del cron)...")
    time.sleep(jitter)

    current_hour = datetime.now().hour
    if not (ACTIVE_HOUR_START <= current_hour < ACTIVE_HOUR_END):
        log(f"Hora actual ({current_hour}h) fuera de la franja activa "
            f"({ACTIVE_HOUR_START}h-{ACTIVE_HOUR_END}h) — probablemente un @reboot tras un corte "
            f"de luz. Se omite esta ejecución sin tocar nada, ya tocará en el próximo cron.")
        return

    if not os.path.isdir(REPO_DIR):
        log(f"ERROR: no existe {REPO_DIR}, aborto")
        sys.exit(1)

    # Candado compartido con check_submissions.py (26 ago 2026, ver REPO_LOCK_PATH): este ciclo
    # puede tardar varios minutos tocando git, así que espera su turno (bloqueante) en vez de
    # arriesgarse a pisar un commit/push a medias de check_submissions.py, que dispara cada
    # pocos minutos. No hace falta soltarlo a mano -- el propio proceso lo libera solo al
    # terminar (aquí main() se llama una única vez por ejecución del script).
    _repo_lock_file = open(REPO_LOCK_PATH, "w")
    fcntl.flock(_repo_lock_file, fcntl.LOCK_EX)

    # PID propio (ver UPDATE_OFFERS_PID_PATH) -- atexit en vez de un finally que envolviera esta
    # función entera (muy grande, alto riesgo de reestructurarla solo para esto): se borra solo
    # al terminar el proceso, sea como sea que termine (éxito, sys.exit(1), excepción sin
    # capturar...).
    with open(UPDATE_OFFERS_PID_PATH, "w") as _pid_f:
        _pid_f.write(str(os.getpid()))
    atexit.register(lambda: os.path.exists(UPDATE_OFFERS_PID_PATH)
                     and os.remove(UPDATE_OFFERS_PID_PATH))

    subprocess.run(["git", "-C", REPO_DIR, "pull", "--quiet"], check=False)

    try:
        with open(OFFERS_PATH, encoding="utf-8") as f:
            existing = json.load(f)
    except Exception as e:
        log(f"ERROR leyendo offers.json existente: {e}. Aborto por seguridad.")
        sys.exit(1)

    existing_offers = {o["id"]: o for o in existing.get("offers", []) if o.get("id")}
    log(f"Catálogo actual: {len(existing_offers)} ofertas")

    # Backfill: ofertas guardadas antes de tener first_seen/last_seen (o la primera vez que se
    # ejecuta esta versión del script). Se les asigna la fecha del propio archivo en vez de "ahora"
    # para no hacer que de golpe parezcan todas recién añadidas.
    backfill_date = existing.get("updated_at") or datetime.now().astimezone().isoformat(
        timespec="seconds"
    )
    for o in existing_offers.values():
        o.setdefault("first_seen", backfill_date)
        o.setdefault("last_seen", backfill_date)

    group_idx = _next_group_index()
    group_names = CATEGORY_GROUPS[group_idx]
    run_categories = {name: KEYWORDS_BY_CATEGORY[name] for name in group_names}
    log(f"Grupo de categorías de esta ejecución ({group_idx + 1}/{len(CATEGORY_GROUPS)}): "
        f"{', '.join(group_names)}")

    for priority_category in PRIORITY_CATEGORIES:
        already_in_group = priority_category in run_categories
        run_categories.setdefault(priority_category, KEYWORDS_BY_CATEGORY[priority_category])
        if not already_in_group:
            log(f"Categoría prioritaria añadida fuera de su grupo: '{priority_category}'")

    # Alertas de usuarios (27 ago 2026): se buscan de verdad como una categoría más, no solo se
    # comparan contra lo que ya salga de las demás -- ver _fetch_alert_keywords() y el trato
    # especial de "sample = keywords" (sin sorteo) más abajo en el bucle de scraping.
    alert_keywords = _fetch_alert_keywords()
    if alert_keywords:
        if len(alert_keywords) > MAX_ALERT_KEYWORDS_PER_RUN:
            random.shuffle(alert_keywords)
            alert_keywords = alert_keywords[:MAX_ALERT_KEYWORDS_PER_RUN]
        run_categories["Alertas"] = alert_keywords
        log(f"Alertas de usuarios añadidas a la búsqueda de hoy: {len(alert_keywords)} "
            f"palabra(s) -- {', '.join(alert_keywords)}")

    boost_categories = set()
    for boost_category in _active_campaign_categories():
        if boost_category in KEYWORDS_BY_CATEGORY:
            already_in_group = boost_category in run_categories
            run_categories.setdefault(boost_category, KEYWORDS_BY_CATEGORY[boost_category])
            boost_categories.add(boost_category)
            log(f"Campaña activa: refuerzo de búsquedas en '{boost_category}'"
                f"{' (ya estaba en el grupo de hoy)' if already_in_group else ''}")
        else:
            log(f"  aviso: categoryTarget '{boost_category}' de una campaña no coincide con "
                f"ninguna categoría conocida, se ignora el boost")

    driver = None
    scraped_count = 0
    searches_since_restart = 0
    new_or_updated = {}
    watched_asins = None
    watched_results = {}
    try:
        driver = build_driver()
        categories = list(run_categories.items())
        random.shuffle(categories)
        for category, keywords in categories:
            if category == 'Alertas':
                # Todas, no una muestra -- aquí interesa cubrir TODAS las alertas activas de
                # los usuarios, ya topadas a MAX_ALERT_KEYWORDS_PER_RUN antes de llegar aquí.
                sample = keywords
            elif category in boost_categories:
                n = CAMPAIGN_KEYWORDS_MAX
                sample = random.sample(keywords, min(n, len(keywords)))
            else:
                n = random.randint(*KEYWORDS_PER_CATEGORY_RANGE)
                sample = random.sample(keywords, min(n, len(keywords)))
            if category == 'Libros':
                # Siempre, no sujeto al sorteo de arriba -- ver LIBROS_GRATIS_KEYWORDS.
                sample = list(dict.fromkeys(sample + LIBROS_GRATIS_KEYWORDS))
            for kw in sample:
                log(f"Buscando '{kw}' ({category})...")
                try:
                    found = scrape_keyword(driver, kw, category)
                except Exception as e:
                    # 15 sep 2026, fallo real encontrado en producción: "HTTPConnectionPool
                    # (host='localhost', port=...): Read timed out" tumbó el ciclo ENTERO sin
                    # guardar nada -- esa excepción no es una WebDriverException (es del propio
                    # cliente HTTP local con el que Selenium habla con chromedriver, una capa
                    # más baja), así que se colaba por este except y llegaba al manejador fatal
                    # de más abajo. Ampliado a Exception: una palabra sola fallando, sea cual
                    # sea el motivo exacto, nunca debe poder tirar todo el trabajo ya hecho de
                    # las demás -- mismo criterio de resiliencia que el resto de este archivo
                    # (multitienda_feeds, cada tienda con su propio try/except aparte).
                    log(f"  error con '{kw}', se salta: {e}")
                    continue
                # "Alertas" es un cajón genérico, no una categoría real de la app (14 sep 2026,
                # pedido explícito: "que lo que busque la gente también se quede guardado en
                # las categorías para todos... si es ropa a ropa, etc"). Para cada oferta
                # encontrada por una alerta, se visita su ficha (mismo driver ya abierto, sin
                # lanzar Chrome nuevo) y se reclasifica con _detect_amazon_category() -- mismo
                # mecanismo que ya usa "Sugerir una oferta". Si no se puede identificar con
                # seguridad, se queda en "Alertas" (mejor no adivinar que adivinar mal, mismo
                # criterio que SUBMISSION_CATEGORY).
                if category == 'Alertas':
                    for offer in found:
                        try:
                            driver.get(offer["url"])
                            real_category = _detect_amazon_category(driver)
                            if real_category:
                                offer["category"] = real_category
                        except Exception:
                            # 15 sep 2026: igual que el except de arriba, ampliado de
                            # WebDriverException a Exception -- un timeout de conexión aquí
                            # tampoco debe tumbar el resto del ciclo, mismo motivo real.
                            pass  # se queda en "Alertas", no debe tumbar el resto del ciclo
                for offer in found:
                    new_or_updated[offer["id"]] = offer
                scraped_count += len(found)
                searches_since_restart += 1
                if searches_since_restart >= DRIVER_RESTART_EVERY_N_SEARCHES:
                    log(f"  {searches_since_restart} búsquedas seguidas con el mismo Chrome, "
                        f"reiniciándolo para no acumular memoria...")
                    try:
                        driver.quit()
                    except Exception:
                        pass
                    # driver = None de entrada -- si build_driver() falla, NO debe quedar
                    # apuntando al que se acaba de cerrar (bug real que se coló aquí la primera
                    # vez: scrape_keyword() sobre un driver ya muerto habría fallado en
                    # silencio, keyword tras keyword, el resto del ciclo entero).
                    driver = None
                    for attempt in range(2):
                        try:
                            driver = build_driver()
                            break
                        except Exception as e:
                            log(f"  aviso: fallo reiniciando Chrome (intento {attempt + 1}/2): "
                                f"{e}")
                    searches_since_restart = 0
                    # Checkpoint aquí, no solo al final -- ver _checkpoint_progress().
                    _checkpoint_progress(existing_offers, new_or_updated)
                    if driver is None:
                        log("  no se pudo reiniciar Chrome tras 2 intentos -- se corta aquí el "
                            "resto de búsquedas de Amazon de este ciclo (multitienda/Quiksilver-"
                            "Roxy siguen intentándose después, y lo ya encontrado no se pierde, "
                            "ver el checkpoint de arriba)")
                        break
                time.sleep(random.uniform(*INTER_SEARCH_DELAY_RANGE))  # no machacar a Amazon
            if driver is None:
                break

        # Favoritos vigilados: solo si el scraping normal de arriba ha ido bien (si no, mejor
        # no arriesgar más peticiones en una sesión que ya pinta rara). Solo se visita
        # directamente el ASIN de los que NO tengan ya un precio fresco de esta misma
        # ejecución o del catálogo público actual — para esos, es gratis, no hace falta visita.
        # driver is not None: si el bucle de arriba se cortó por no poder reiniciar Chrome, no
        # hay con qué visitar nada más aquí (ver el break de más arriba).
        if scraped_count > 0 and driver is not None:
            watched_asins = _fetch_watched_asins()
            if watched_asins:
                already_fresh = set(new_or_updated) | set(existing_offers)
                to_visit = [a for a in watched_asins if a not in already_fresh]
                random.shuffle(to_visit)
                if len(to_visit) > MAX_WATCHED_DIRECT_VISITS_PER_RUN:
                    log(f"{len(to_visit)} favoritos vigilados sin precio fresco, se visitan "
                        f"solo {MAX_WATCHED_DIRECT_VISITS_PER_RUN} esta vez (el resto, en "
                        f"próximas ejecuciones)")
                    to_visit = to_visit[:MAX_WATCHED_DIRECT_VISITS_PER_RUN]
                for asin in to_visit:
                    log(f"Comprobando favorito vigilado {asin} directamente...")
                    result = scrape_product_page(driver, asin)
                    if result:
                        watched_results[asin] = result
                    time.sleep(random.uniform(*INTER_SEARCH_DELAY_RANGE))
            elif watched_asins is not None:
                log("  ningún favorito vigilado activo ahora mismo")
    except Exception as e:
        log(f"ERROR fatal durante el scraping: {e}. Aborto sin tocar offers.json.")
        sys.exit(1)
    finally:
        if driver is not None:
            driver.quit()

    # Multi-tienda (Leroy Merlin, Stylevana — ver multitienda_feeds.py): independiente del
    # scraping de Amazon de arriba, nunca debe poder tumbar el ciclo entero. Se mezcla en el
    # mismo new_or_updated para que app/web/Telegram lean todo del mismo offers.json (un solo
    # catálogo, no pipelines paralelos) — ver sync_telegram_group_topics() más abajo, que ya
    # publica por categoría sin distinguir tienda.
    try:
        multitienda_offers = fetch_multitienda_offers(log)
    except Exception as e:
        log(f"aviso: fallo en la ingesta multi-tienda, se continúa sin ella este ciclo: {e}")
        multitienda_offers = {}
    new_or_updated.update(multitienda_offers)

    # Quiksilver/Roxy (15 sep 2026, ver quiksilver_roxy_scraper.py): aceptadas en Tradedoubler
    # pero SIN precio de referencia en su feed -- se escrapea su propia web de rebajas
    # directamente (Selenium, perfil normal, ya libre porque el driver de Amazon de arriba ya se
    # cerró). Aparte de multitienda_feeds.py a propósito (ese archivo es solo HTTP/feeds, meter
    # aquí un Selenium habría acoplado dos cosas muy distintas) y con su propio try/except, mismo
    # criterio que arriba: un fallo aquí nunca debe tumbar el ciclo ni las demás tiendas.
    try:
        quiksilver_roxy_offers = fetch_quiksilver_roxy_offers(log)
    except Exception as e:
        log(f"aviso: fallo en Quiksilver/Roxy, se continúa sin ellas este ciclo: {e}")
        quiksilver_roxy_offers = {}
    new_or_updated.update(quiksilver_roxy_offers)

    # Rowenta/Tefal/ToysRus (20 sep 2026, ver groupeseb_toysrus_scraper.py): mismo espíritu que
    # Quiksilver/Roxy de arriba, pero con un mínimo de descuento más bajo (15% en vez de 30%)
    # pedido explícito del usuario tras confirmar que ninguna llega al 30% estándar ahora mismo.
    try:
        groupeseb_toysrus_offers = fetch_groupeseb_toysrus_offers(log)
    except Exception as e:
        log(f"aviso: fallo en Rowenta/Tefal/ToysRus, se continúa sin ellas este ciclo: {e}")
        groupeseb_toysrus_offers = {}
    new_or_updated.update(groupeseb_toysrus_offers)

    if len(new_or_updated) == 0:
        log(
            "No se ha encontrado NINGUNA oferta nueva/actualizada en esta ejecución, ni de "
            "Amazon ni de multi-tienda (posible bloqueo de Amazon, cambio de HTML, o fallo de "
            "red en los feeds de Awin). Abortando sin tocar offers.json."
        )
        sys.exit(1)

    now_iso = datetime.now().astimezone().isoformat(timespec="seconds")

    # Fusión por ASIN. Ofertas nuevas de verdad → first_seen = ahora (para que la app las pueda
    # mostrar arriba, "más recientes primero"). Ofertas ya existentes que se han vuelto a ver →
    # conservan su first_seen original (no son nuevas) pero se actualiza el precio/descuento a lo
    # último visto y se refresca last_seen (para que no las pode la limpieza de caducadas).
    merged = dict(existing_offers)
    # Precio antes/después por ASIN, solo de lo tocado esta ejecución (new_or_updated) -- para
    # avisar a quien tenga la campana de favoritos activada (ver notify_favorite_price_changes()
    # más abajo, 27 ago 2026). Se calcula ANTES de pisar new_offer en merged, con el precio viejo
    # de existing_offers todavía disponible.
    price_changes = {}
    # Ofertas nuevas de verdad este ciclo (no vistas en ningún ciclo anterior) -- para las
    # alertas de palabra clave de abajo, que solo deben avisar una vez por oferta, el ciclo en
    # que aparece, no cada vez que se vuelve a ver mientras siga viva (27 ago 2026).
    brand_new_asins = set()
    for asin, new_offer in new_or_updated.items():
        prior = existing_offers.get(asin)
        if prior is not None:
            try:
                old_price, new_price = float(prior.get("price")), float(new_offer.get("price"))
                if new_price < old_price:
                    price_changes[asin] = "down"
                elif new_price > old_price:
                    price_changes[asin] = "up"
            except (TypeError, ValueError):
                pass
        else:
            brand_new_asins.add(asin)
        new_offer["first_seen"] = prior["first_seen"] if prior else now_iso
        new_offer["last_seen"] = now_iso
        merged[asin] = new_offer

    # Nombre de tienda al día en TODAS sus ofertas (24 sep 2026, hallazgo real: tras cambiar
    # "YSL Beauty" -> "Yves Saint Laurent", las ofertas viejas no vistas en este ciclo seguían
    # con el nombre antiguo y la app podía enseñar cualquiera de los dos). Se toma el
    # store_label de lo recién visto en este ciclo para cada tienda.
    fresh_labels = {}
    for o in new_or_updated.values():
        if o.get("store") and o.get("store_label"):
            fresh_labels[o["store"]] = o["store_label"]
    for o in merged.values():
        label = fresh_labels.get(o.get("store"))
        if label and o.get("store_label") != label:
            o["store_label"] = label

    # Códigos de descuento caducados fuera de todo el catálogo (23 sep 2026, ver
    # prune_expired_coupons en multitienda_feeds.py).
    try:
        from multitienda_feeds import prune_expired_coupons
        prune_expired_coupons(merged, new_or_updated, log)
    except Exception as e:
        log(f"aviso: no se pudieron revisar los códigos caducados: {e!r}")

    # "Que ellos las puedan eliminar" (26 ago 2026): retira del catálogo las ofertas cuyo autor
    # ha borrado su propia sugerencia desde entonces (ver _reconcile_deleted_submissions()). Se
    # hace aquí, ya con `merged` construido, para que gane siempre sobre cualquier otra fuente
    # que la hubiera vuelto a traer este mismo ciclo (aunque no debería pasar -- Amazon ya no la
    # sugiere ninguna búsqueda por keyword porque no tiene keyword asociada).
    try:
        removed_by_author = _reconcile_deleted_submissions(log)
        for offer_id in removed_by_author:
            merged.pop(offer_id, None)
    except Exception as e:
        log(f"aviso: fallo comprobando sugerencias borradas por su autor, se omite esta vez: {e}")

    # Revalida con GetItems el precio real de todo lo de Amazon ya en el catálogo (ver
    # refresh_amazon_offers() arriba) -- ANTES de watched_prices.json para que los favoritos
    # vigilados también lleven el precio recién confirmado, no el de hasta 2 días atrás.
    try:
        refresh_amazon_offers(merged, now_iso, log)
    except Exception as e:
        log(f"aviso: fallo revalidando precios de Amazon con GetItems, se omite esta vez: {e!r}")

    # Favoritos vigilados: si se ha podido preguntar a Firestore esta vez (watched_asins no es
    # None), se reconstruye watched_prices.json entero a partir de la lista actual — así un
    # ASIN que ya nadie tiene en favoritos desaparece solo del archivo, sin lógica de poda
    # aparte. Mismo esquema de campos que offers.json ("offers"/Offer.fromJson en la app), para
    # poder reutilizar el mismo modelo Dart al leerlo.
    watched_written = False
    if watched_asins is not None:
        try:
            with open(WATCHED_PATH, encoding="utf-8") as f:
                existing_watched = json.load(f).get("prices", {})
        except Exception:
            existing_watched = {}

        watched_final = {}
        for asin in watched_asins:
            fresh = watched_results.get(asin) or merged.get(asin)
            prior = existing_watched.get(asin)
            if fresh is not None:
                watched_final[asin] = {
                    "id": asin,
                    "title": fresh.get("title", ""),
                    "category": fresh.get("category") or (prior or {}).get("category") or "Otros",
                    "price": fresh.get("price"),
                    "original_price": fresh.get("original_price", fresh.get("price")),
                    "discount_percent": fresh.get("discount_percent", 0),
                    "is_flash": bool(fresh.get("is_flash", False)),
                    "image": fresh.get("image", ""),
                    "url": fresh.get("url") or f"https://www.amazon.es/dp/{asin}?tag={AFFILIATE_TAG}",
                    "first_seen": (prior or {}).get("first_seen", now_iso),
                    "checked_at": now_iso,
                    "rating": fresh.get("rating"),
                    "rating_count": fresh.get("rating_count"),
                }
            elif prior is not None:
                watched_final[asin] = prior  # sin novedad esta vez, se conserva tal cual

        removed = set(existing_watched) - set(watched_final)
        if removed or watched_final != existing_watched:
            log(f"watched_prices.json: {len(watched_final)} favoritos vigilados "
                f"({len(watched_results)} comprobados directamente esta vez"
                f"{f', {len(removed)} retirados porque ya nadie los tiene en favoritos' if removed else ''}).")
            with open(WATCHED_PATH, "w", encoding="utf-8") as f:
                json.dump(
                    {"updated_at": now_iso, "prices": watched_final},
                    f, ensure_ascii=False, indent=2,
                )
            watched_written = True

    # Poda: ofertas no vistas en ninguna pasada reciente (probablemente ya no existan o el
    # descuento haya desaparecido). No se aplica si dejaría el catálogo por debajo del mínimo.
    cutoff = datetime.now().astimezone() - timedelta(days=STALE_AFTER_DAYS)

    def _is_fresh(offer):
        try:
            return datetime.fromisoformat(offer["last_seen"]) >= cutoff
        except Exception:
            return True  # si no se puede leer la fecha, no se borra por precaución

    # RETIRADA INMEDIATA DE LAS TIENDAS DE FEED (27 oct 2026, petición del usuario: "hay que
    # hacer que se revise automáticamente y se elimine si ya no existe").
    #
    # La poda de STALE_AFTER_DAYS espera DOS DÍAS, y para un feed eso es demasiado: el feed
    # trae el catálogo COMPLETO de su tienda en cada ciclo, así que una oferta que no viene ya
    # no existe hoy, no dentro de dos días. Donde más se nota es en el outlet de LG, que es
    # producto de exposición y de una sola unidad: puede agotarse en una hora, y hasta ahora
    # habría seguido anunciándose hasta 48 h.
    #
    # Solo se tocan las tiendas que HAN BAJADO su feed bien en este ciclo
    # (multitienda_feeds.TIENDAS_OK_ULTIMO_CICLO). Una tienda cuyo feed falló no entra en esa
    # lista y se queda intacta: un fallo de red no puede vaciar una tienda entera.
    tiendas_ok = set(getattr(multitienda_feeds, "TIENDAS_OK_ULTIMO_CICLO", set()))
    if tiendas_ok:
        vivas_ahora = {k for k, v in multitienda_offers.items()}
        fuera = [k for k, v in merged.items()
                 if v.get("store") in tiendas_ok and k not in vivas_ahora]
        # El tope de seguridad de siempre: si esto dejara el catálogo bajo mínimos, algo va mal
        # y es mejor no tocar nada.
        if fuera and len(merged) - len(fuera) >= MIN_TOTAL_OFFERS:
            por_tienda = {}
            for k in fuera:
                t = merged[k].get("store")
                por_tienda[t] = por_tienda.get(t, 0) + 1
                del merged[k]
            log(f"Retiradas al momento {len(fuera)} ofertas que ya no vienen en su feed: "
                f"{', '.join(f'{t} {n}' for t, n in sorted(por_tienda.items()))}")
        elif fuera:
            log(f"Se omite la retirada inmediata de {len(fuera)} ofertas de feed: dejaría el "
                f"catálogo por debajo del mínimo.")

    # Tope por tienda (ver STORE_CATALOG_CAP arriba): se aplica aquí, tras la retirada inmediata
    # de feed y antes de la poda por antigüedad, para que ambas solo tengan que revisar lo que de
    # verdad se va a publicar.
    by_store = collections.defaultdict(list)
    for k, o in merged.items():
        by_store[o.get("store", "amazon")].append((k, o))
    for store, items in by_store.items():
        if store not in CAPPED_STORES or len(items) <= STORE_CATALOG_CAP:
            continue
        items.sort(key=lambda kv: kv[1].get("discount_percent", 0), reverse=True)
        for k, _ in items[STORE_CATALOG_CAP:]:
            del merged[k]
        log(f"[{store}] tope de {STORE_CATALOG_CAP}: se retiran {len(items) - STORE_CATALOG_CAP} "
            f"con menor descuento (quedan las {STORE_CATALOG_CAP} mejores).")

    pruned = {k: v for k, v in merged.items() if _is_fresh(v)}
    if len(pruned) >= MIN_TOTAL_OFFERS:
        removed = len(merged) - len(pruned)
        if removed:
            log(f"Se retiran {removed} ofertas no vistas en los últimos {STALE_AFTER_DAYS} días "
                f"(ya no parecen disponibles).")
        merged = pruned
    else:
        log("Se omite la limpieza de ofertas caducadas esta vez: dejaría el catálogo por debajo "
            "del mínimo.")

    if len(merged) < MIN_TOTAL_OFFERS:
        log(
            f"Catálogo resultante ({len(merged)}) por debajo del mínimo "
            f"({MIN_TOTAL_OFFERS}). Aborto sin tocar offers.json."
        )
        sys.exit(1)

    log(f"Ofertas nuevas/actualizadas esta ejecución: {len(new_or_updated)}. "
        f"Catálogo final: {len(merged)}.")

    # 10 oct 2026: hora de fin REAL de las ofertas flash de Amazon, para el contador de los
    # Flash en la app. El scraping (Selenium) solo marca is_flash sí/no; la hora de fin la trae
    # la Creators API vía dealDetails (verificado en vivo). Aquí, tras armar el catálogo, se
    # pregunta por los ASIN flash de Amazon y se les añade flash_end/percent_claimed. HTTP puro,
    # sin Selenium. Degradación limpia: si la API falla o no devuelve una oferta, esa se queda
    # sin flash_end y la app cae al aviso genérico "TERMINA PRONTO" -- nunca se inventa una hora.
    # Ofertas Flash reales de Amazon desde la pagina "Ofertas por tiempo limitado" (11 oct 2026).
    # Cada ciclo se reconstruye: se LIMPIA is_flash de todas las de Amazon (las caducadas y las
    # que ya no esten en deals salen solas de la seccion Flash, que filtra por is_flash en la app)
    # y se re-marcan solo las que la API confirma como deal con endTime dentro de FLASH_MAX_HOURS.
    try:
        for _o in merged.values():
            if "amazon.es/dp/" in (_o.get("url") or "") and _o.get("is_flash"):
                _o["is_flash"] = False
                _o.pop("flash_end", None)
                _o.pop("percent_claimed", None)
        deal_asins = scrape_amazon_deal_asins()
        # Cap a las 150 primeras: son las MEJORES (Amazon las pone arriba) y evita que get_items
        # (sin throttle, lo usa todo el ciclo) se sature con 300+ ASIN y Amazon corte la mitad por
        # rate limit -> perderiamos flash buenas. 150 = ~15 llamadas, sin rate limit.
        deal_asins = deal_asins[:150]
        log(f"Deals Amazon: {len(deal_asins)} ASIN (top de la pagina de ofertas por tiempo limitado).")
        added = 0
        if deal_asins:
            deal_items = _get_items_throttled(deal_asins)
            deal_offers = paapi.offers_from_items(
                deal_items or [], min_discount_percent=FLASH_MIN_DISCOUNT)
            now_utc = datetime.now(timezone.utc)
            for o in deal_offers:
                asin = o["id"]
                # 13 oct 2026 (pedido del usuario: "una flash SIN tiempo restante no es flash"):
                # SOLO entra en Flash la que tiene cuenta atras REAL de la API y termina pronto
                # (<=FLASH_MAX_HOURS). Las demas de la deals page NO van a Flash (siguen como oferta
                # normal de Amazon si ya estaban en el catalogo; aqui simplemente no se marcan).
                fe = o.get("flash_end")
                if not fe:
                    continue
                try:
                    end_dt = datetime.fromisoformat(fe.replace("Z", "+00:00"))
                except Exception:
                    continue
                if not (now_utc < end_dt <= now_utc + timedelta(hours=FLASH_MAX_HOURS)):
                    continue  # sin cuenta atras viva dentro del margen -> no es flash
                o["is_flash"] = True
                o["url"] = f"https://www.amazon.es/dp/{asin}?tag={AFFILIATE_TAG}"
                existing = merged.get(asin)
                if existing and existing.get("category"):
                    o["category"] = existing["category"]
                else:
                    o["category"] = _flash_guess_category(o.get("title"))
                merged[asin] = {**(existing or {}), **o}
                added += 1
        log(f"Ofertas Flash (<= {FLASH_MAX_HOURS}h, >= {FLASH_MIN_DISCOUNT}%): {added} desde la deals page.")
    except Exception as e:
        log(f"aviso: fallo trayendo ofertas flash de Amazon ({e}); se sigue sin ellas.")

    # Especial Halloween (14-oct, pedido del usuario: publicar antes de Halloween para que de
    # tiempo a comprar). Mismo patron que Flash: se re-etiqueta cada ciclo desde el archivo
    # persistente halloween_offers.json para que la seccion sobreviva al cron, y se retira sola
    # pasado el 1-nov. La portada crea la categoria sola si hay >=4 ofertas.
    try:
        _HW_CAT = "Especial Halloween"
        from datetime import date as _date
        _hw_on = _date.today() <= _date(2026, 11, 1)
        _hw_path = os.path.join(REPO_DIR, "halloween_offers.json")
        if _hw_on and os.path.isfile(_hw_path):
            with open(_hw_path, encoding="utf-8") as _f:
                _hw = json.load(_f)
            _hw_list = _hw.get("offers", _hw) if isinstance(_hw, dict) else _hw
            # 20 oct 2026, aviso del usuario: "lo de halloween se han quedado con esas
            # ofertas ya caducadas y no hace scrapping". Tenia razon y la culpa era de la
            # rama else de aqui abajo: si el producto NO aparecia en merged -- o sea, si el
            # ciclo no lo habia encontrado vivo porque caduco, se quedo sin stock o perdio el
            # descuento -- se volvia a meter IGUALMENTE desde el fichero congelado, y encima
            # con last_seen = ahora. Dos consecuencias:
            #   1. Se publicaban ofertas muertas como si estuvieran vivas.
            #   2. La limpieza de "no vistas en 2 dias" no las retiraba nunca, porque cada
            #      ciclo se les falsificaba la fecha.
            # Comprobado con la API el 20 oct sobre las 54: 3 ya no existian y 9 de las vivas
            # habian perdido el descuento por completo. 12 de 54 eran mentira.
            #
            # Ahora: las que el ciclo ya ha visto vivas se re-etiquetan igual que antes; las
            # que no, se revalidan UNA a una contra la API y solo entran si siguen teniendo
            # descuento real. Si la API no contesta (fallo de red) se conserva lo que hubiera
            # con SU fecha original, nunca falsificada, para que la limpieza normal pueda
            # retirarla si de verdad ha muerto.
            _n = _revalidadas = _descartadas = 0
            _pendientes = []
            for _o in _hw_list:
                _asin = _o.get("id")
                if not _asin:
                    continue
                _ex = merged.get(_asin)
                if _ex:
                    _ex["category"] = _HW_CAT
                    _ex["store"] = "halloween"
                    _ex["store_label"] = "Especial Halloween"
                    _n += 1
                else:
                    _pendientes.append(_o)

            if _pendientes:
                import amazon_paapi as _paapi
                _res = _paapi.get_items([_o["id"] for _o in _pendientes])
                _frescos, _fallidos = ({}, set())
                if _res:
                    _items, _fallidos = _res
                    for _it in _items:
                        for _l in (_it.get("offersV2", {}).get("listings") or []):
                            _pr = (_l.get("price") or {}).get("money", {}).get("amount")
                            _sb = (_l.get("price") or {}).get("savingBasis", {}).get("money", {}).get("amount")
                            if _pr is not None and _sb and _sb > _pr:
                                _frescos[_it.get("asin")] = (round(float(_pr), 2), round(float(_sb), 2))
                            break
                for _o in _pendientes:
                    _asin = _o["id"]
                    if _asin in _frescos:
                        _pr, _sb = _frescos[_asin]
                        merged[_asin] = {**_o, "category": _HW_CAT, "store": "halloween",
                                         "store_label": "Especial Halloween", "is_flash": False,
                                         "price": _pr, "original_price": _sb,
                                         "discount_percent": round((1 - _pr / _sb) * 100),
                                         "first_seen": _o.get("first_seen") or now_iso,
                                         "last_seen": now_iso}
                        _n += 1
                        _revalidadas += 1
                    elif _asin in _fallidos:
                        # Sin comprobar por un fallo de red: se mantiene tal cual estaba, con
                        # SU last_seen de siempre. Si de verdad murio, la limpieza la quitara.
                        merged[_asin] = {**_o, "category": _HW_CAT, "store": "halloween",
                                         "store_label": "Especial Halloween", "is_flash": False}
                        _n += 1
                    else:
                        _descartadas += 1
            log(f"Especial Halloween: {_n} ofertas publicadas "
                f"({_revalidadas} revalidadas contra la API, {_descartadas} descartadas por "
                f"haber caducado o perdido el descuento). Activo hasta 1-nov.")
        elif not _hw_on:
            _r = 0
            for _o in merged.values():
                if _o.get("category") == _HW_CAT:
                    _o["category"] = _flash_guess_category(_o.get("title"))
                    _o["store"] = "amazon"
                    _o["store_label"] = "Amazon"
                    _r += 1
            if _r:
                log(f"Especial Halloween terminado: {_r} ofertas devueltas a su categoria.")
    except Exception as _e:
        log(f"aviso: fallo en el bloque Especial Halloween ({_e}); se sigue sin el.")

    output = {
        "updated_at": now_iso,
        "affiliate_tag": AFFILIATE_TAG,
        "offers": diversify_order(list(merged.values())),
    }

    with open(OFFERS_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    # PUBLICAR LO PRIMERO (23 oct 2026). Esta llamada estaba al final, después del commit y del
    # push, y el 20 de octubre un push rechazado mató el ciclo justo antes de llegar aquí: tres
    # días sirviendo el catálogo del día 20, con el 28% de los precios de Amazon ya caducados.
    #
    # El orden correcto es éste y no el otro: publicar es lo único que la gente nota, y git es
    # el historial. Que falle el historial no puede impedir que se publiquen precios buenos.
    deploy_offers_to_netlify()

    # Catálogo ampliado: YA NO se genera aquí (26 ago 2026, bug real: descargar los 7 feeds
    # completos de Leroy Merlin dejaba la Pi sin memoria y el proceso entero moría por SIGKILL
    # del kernel -- un try/except normal NO protege contra esto, el OOM killer no da opción a
    # capturar nada, así que se perdía TAMBIÉN el commit/push de offers.json que venía después
    # en el mismo proceso). Movido a generate_extended_catalog_cron.py, proceso aparte con su
    # propio cron (ver crontab en la Pi / RASPI_REBAJASDIARIAS.md) -- si ese proceso muere, este
    # ciclo normal ni se entera.
    git_paths = ["offers.json"]
    if watched_written:
        git_paths.append("watched_prices.json")
    if os.path.isfile(SUBMISSION_OFFERS_PATH):
        git_paths.append("submission_offers.json")
    # 17 sep 2026, pedido explícito: "cuando termine la campaña que se elimine todo" -- se
    # comprueba en cada ciclo (barato, casi siempre no hay nada que borrar) para que una
    # campaña caducada desaparezca del todo sola, sin depender de que alguien la borre a mano.
    if _prune_expired_campaigns():
        git_paths.append("campaign.json")
    subprocess.run(["git", "-C", REPO_DIR, "add"] + git_paths, check=True)
    diff = subprocess.run(["git", "-C", REPO_DIR, "diff", "--cached", "--quiet"])
    if diff.returncode == 0:
        log("Sin cambios respecto al commit anterior, no se hace commit.")
    else:
        commit_msg = (
            f"Actualiza ofertas ({len(new_or_updated)} nuevas/actualizadas, "
            f"{len(merged)} totales)"
            + (", favoritos vigilados" if watched_written else "")
            + f" — {output['updated_at']}"
        )
        subprocess.run(["git", "-C", REPO_DIR, "commit", "-m", commit_msg], check=True)
        push = subprocess.run(["git", "-C", REPO_DIR, "push"], capture_output=True, text=True)
        if push.returncode != 0:
            # 15 sep 2026, fallo real en producción: el ciclo llevaba horas corriendo (pausas
            # de alertas intercaladas lo alargan mucho) y mientras tanto se habían hecho commits
            # directos al repo desde fuera (campaign.json, hero_banner.json...) -- el remoto ya
            # no era un fast-forward del local, "! [rejected] ... (fetch first)". Resultado real
            # antes de este arreglo: Quiksilver/Roxy quedaron 40+40 ofertas reales calculadas
            # pero sin llegar nunca a producción, con el ciclo entero muerto (sys.exit(1)) hasta
            # que alguien lo arreglara a mano. Un solo reintento con pull --rebase (nunca hay
            # conflicto real de verdad -- nadie más toca offers.json a mano) antes de rendirse.
            log(f"aviso: push rechazado, probablemente el remoto avanzó mientras corría "
                f"este ciclo -- reintentando con git pull --rebase: {push.stderr}")
            rebase = subprocess.run(
                ["git", "-C", REPO_DIR, "pull", "--rebase", "--quiet"],
                capture_output=True, text=True,
            )
            if rebase.returncode != 0:
                # Ya NO se corta el ciclo aquí (23 oct 2026). Esto es exactamente lo que pasó:
                # el 20 de octubre el repositorio se quedó divergido, el rebase no pudo
                # arreglarlo y el `sys.exit(1)` mataba el ciclo JUSTO ANTES del deploy a
                # Netlify. Tres días sirviendo el catálogo del día 20, con el 28% de los
                # precios de Amazon ya caducados, por un problema de git que no tiene nada que
                # ver con publicar.
                #
                # Git es el historial; Netlify es lo que lee la gente. Que falle el historial
                # no puede impedir que la gente vea precios buenos.
                log(f"ERROR: el rebase automático falló, hay que arreglar el repositorio a "
                    f"mano: {rebase.stderr}")
                notify_telegram(
                    "⚠️ El repositorio del catálogo está divergido y no se puede hacer push. "
                    "El catálogo SÍ se está publicando igualmente, pero hay que reconciliar "
                    "git a mano.")
                return
            push = subprocess.run(["git", "-C", REPO_DIR, "push"], capture_output=True, text=True)
            if push.returncode != 0:
                log(f"ERROR haciendo push (tras reintento): {push.stderr}")
                notify_telegram("⚠️ No se puede hacer push del catálogo a git. Publicado en "
                                "Netlify igualmente; hay que mirar el repositorio.")
                return
            log("Push realizado correctamente tras reintento con pull --rebase.")
        else:
            log("Push realizado correctamente.")
        # (el deploy ya se hizo arriba, nada más escribir offers.json)
        notify_telegram(
            f"📦 RebajasDiarias actualizado: {len(new_or_updated)} ofertas nuevas/actualizadas, "
            f"{len(merged)} en total."
        )
        # Push a la app (11 ago 2026) — solo aquí, en la rama donde hubo un commit/push real;
        # nunca en un ciclo sin cambios. Desde el 28 sep ya no se manda en el momento: se apunta
        # y sale una sola vez al día a las CATALOG_PUSH_HOUR (ver queue_catalog_push). La
        # llamada de después es solo el respaldo por si sync_search_stats.py no lo mandó.
        queue_catalog_push(brand_new_asins)
        send_daily_catalog_push_if_due()
        # Avisos personales de cambio de precio en favoritos (27 ago 2026) -- misma rama que el
        # push genérico de arriba, con las mismas garantías (solo en ciclos con push real).
        notify_favorite_price_changes(price_changes, merged)
        # Alertas de palabra clave/marca (27 ago 2026) -- misma rama, mismas garantías.
        notify_keyword_alerts(brand_new_asins, merged)

    # Publicación en el grupo público de Telegram: se hace DESPUÉS del push, no antes (cambiado
    # el 11 ago 2026) — así una tanda larga (p.ej. el primer envío del catálogo completo al tema
    # "Todas las Ofertas", ver TELEGRAM_ALL_OFFERS_CATEGORY) nunca retrasa que la web/app vean el
    # catálogo nuevo. Se hace siempre que el catálogo final es válido, haya habido o no cambios
    # que comitear a git.
    sync_telegram_group_topics(list(merged.values()))

    log("=== Fin ===")


if __name__ == "__main__":
    main()
