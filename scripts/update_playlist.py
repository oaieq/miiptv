import os
import re
import time
import shutil
import tempfile
import requests

from urllib.parse import urljoin, urlparse
from concurrent.futures import ThreadPoolExecutor, as_completed

# ==========================================
# CONFIGURACION
# ==========================================

SOURCES = {
    "ES": [
        "https://iptv-org.github.io/iptv/countries/es.m3u"
    ],
    "RO": [
        "https://iptv-org.github.io/iptv/countries/ro.m3u"
    ]
}

LOGOS_URL = "https://iptv-org.github.io/api/logos.json"

# Pro TV: enlace nuevo y respaldo de IPTV-org
PROTV_NEW_URL = (
    "https://cmero-ott-live.ssl.cdn.cra.cz/channels/"
    "cme-ro-voyo-news/playlist.m3u8?offsetSeconds=0&url=0"
)

PROTV_NAME_PATTERN = re.compile(
    r"^pro\s*tv(?:\s+hd)?$",
    re.IGNORECASE
)

OUTPUT_DIR = "output"

TIMEOUT = 20
DOWNLOAD_TIMEOUT = 30
LOGO_TIMEOUT = 10

MAX_WORKERS = 20
RETRIES = 2

MAX_HLS_VARIANTS = 3
MAX_HLS_SEGMENTS = 3

HEADERS = {
    "User-Agent": "VLC/3.0.20 LibVLC/3.0.20"
}


# ==========================================
# DESCARGAR BASE DE DATOS DE LOGOS
# ==========================================

def download_logo_map():

    for intento in range(RETRIES + 1):

        try:
            response = requests.get(
                LOGOS_URL,
                headers=HEADERS,
                timeout=DOWNLOAD_TIMEOUT
            )

            response.raise_for_status()

            logos = response.json()
            logo_map = {}

            for item in logos:

                channel = item.get("channel")
                feed = item.get("feed") or ""
                url = item.get("url")

                if not channel or not url:
                    continue

                key = (channel, feed)

                priority = (
                    not item.get("in_use", False),
                    item.get("format") != "SVG"
                )

                if key not in logo_map:
                    logo_map[key] = (priority, url)

                elif priority < logo_map[key][0]:
                    logo_map[key] = (priority, url)

            result = {
                key: value[1]
                for key, value in logo_map.items()
            }

            print(f"Logos disponibles: {len(result)}")

            return result

        except (requests.RequestException, ValueError) as error:

            print(
                f"Error descargando logos "
                f"(intento {intento + 1}/{RETRIES + 1}): {error}"
            )

            if intento < RETRIES:
                time.sleep(2)

    print("No se pudo descargar la base de logos.")
    print("Se conservarán los logos originales.")

    return {}


# ==========================================
# AÑADIR LOGOS QUE FALTAN
# ==========================================

def add_missing_logo(extinf, logo_map):

    existing = re.search(
        r'\btvg-logo="([^"]*)"',
        extinf,
        re.IGNORECASE
    )

    if existing and existing.group(1).strip():
        return extinf

    tvg_id = re.search(
        r'\btvg-id="([^"]*)"',
        extinf,
        re.IGNORECASE
    )

    if not tvg_id or not tvg_id.group(1).strip():
        return extinf

    channel_id = tvg_id.group(1).strip()

    if "@" in channel_id:
        channel, feed = channel_id.split("@", 1)
    else:
        channel, feed = channel_id, ""

    logo = (
        logo_map.get((channel, feed))
        or logo_map.get((channel, ""))
    )

    if not logo:
        return extinf

    if existing:

        return (
            extinf[:existing.start(1)]
            + logo
            + extinf[existing.end(1):]
        )

    return extinf.replace(
        ",",
        f' tvg-logo="{logo}",',
        1
    )


# ==========================================
# COMPROBAR LOGOS
# ==========================================

def check_logo(url):

    if not url:
        return False

    for intento in range(RETRIES + 1):

        response = None

        try:

            response = requests.get(
                url,
                headers=HEADERS,
                timeout=LOGO_TIMEOUT,
                stream=True,
                allow_redirects=True
            )

            if response.status_code != 200:

                if intento < RETRIES:
                    time.sleep(1)

                continue

            content_type = response.headers.get(
                "Content-Type", ""
            ).lower()

            if "image/" not in content_type:
                return False

            data = next(
                response.iter_content(chunk_size=512),
                b""
            )

            return bool(data)

        except requests.RequestException:

            if intento < RETRIES:
                time.sleep(1)

        finally:

            if response is not None:
                response.close()

    return False


# ==========================================
# DESCARGAR LISTAS M3U
# ==========================================

def download_playlist(url):

    for intento in range(RETRIES + 1):

        try:

            response = requests.get(
                url,
                timeout=DOWNLOAD_TIMEOUT,
                headers=HEADERS
            )

            response.raise_for_status()

            contenido = response.text.lstrip(
                "\ufeff \r\n\t"
            )

            if not contenido.startswith("#EXTM3U"):

                raise ValueError(
                    "La respuesta no contiene una cabecera M3U válida."
                )

            if not parse_playlist(contenido):

                raise ValueError(
                    "La lista M3U no contiene canales válidos."
                )

            return contenido

        except (requests.RequestException, ValueError) as error:

            print(
                f"Error descargando {url} "
                f"(intento {intento + 1}/{RETRIES + 1}): {error}"
            )

            if intento < RETRIES:
                time.sleep(2)

    return None


# ==========================================
# PARSEAR LISTA M3U
# ==========================================

def parse_playlist(content):

    channels = []
    pending_info = None

    for line in content.splitlines():

        line = line.strip()

        if not line:
            continue

        if line.startswith("#EXTINF"):

            pending_info = line

        elif pending_info and not line.startswith("#"):

            if line.startswith(("http://", "https://")):
                channels.append((pending_info, line))

            pending_info = None

    return channels


# ==========================================
# ASIGNAR GRUPOS
# ==========================================

def assign_group(extinf, country):

    group = "ESPAÑA" if country == "ES" else "RUMANIA"

    if re.search(r'group-title="[^"]*"', extinf):

        return re.sub(
            r'group-title="[^"]*"',
            f'group-title="{group}"',
            extinf,
            count=1
        )

    return extinf.replace(
        ",",
        f' group-title="{group}",',
        1
    )


# ==========================================
# DETECTAR LISTAS HLS
# ==========================================

def is_hls_playlist(content, content_type=""):

    text = content.lstrip("\ufeff \r\n\t")

    content_type = content_type.lower()

    return (
        text.startswith("#EXTM3U")
        or "mpegurl" in content_type
    )


# ==========================================
# COMPROBAR SEGMENTO DE VIDEO
# ==========================================

def check_video_segment(url):

    for intento in range(RETRIES + 1):

        try:

            with requests.get(
                url,
                headers=HEADERS,
                timeout=TIMEOUT,
                stream=True,
                allow_redirects=True
            ) as response:

                if response.status_code not in (200, 206):

                    raise requests.RequestException(
                        f"HTTP {response.status_code}"
                    )

                content_type = response.headers.get(
                    "Content-Type", ""
                ).lower()

                if (
                    "text/html" in content_type
                    or "mpegurl" in content_type
                ):
                    return False

                data = next(
                    response.iter_content(chunk_size=1024),
                    b""
                )

                if not data:
                    raise requests.RequestException(
                        "Segmento vacío"
                    )

                if data.lstrip(
                    b"\xef\xbb\xbf \r\n\t"
                ).startswith(b"#EXTM3U"):
                    return False

                return True

        except requests.RequestException:

            if intento < RETRIES:
                time.sleep(1)

    return False


# ==========================================
# COMPROBAR LISTA HLS
# ==========================================

def check_hls_playlist(url, depth=0):

    if depth > 2:
        return False

    for intento in range(RETRIES + 1):

        try:

            with requests.get(
                url,
                headers=HEADERS,
                timeout=TIMEOUT,
                allow_redirects=True
            ) as response:

                response.raise_for_status()

                content = response.text

                content_type = response.headers.get(
                    "Content-Type", ""
                )

                base_url = response.url

            if not is_hls_playlist(content, content_type):
                return False

            lines = [
                line.strip()
                for line in content.splitlines()
                if line.strip()
            ]

            variants = []

            for index, line in enumerate(lines):

                if line.startswith("#EXT-X-STREAM-INF"):

                    for next_line in lines[index + 1:]:

                        if not next_line.startswith("#"):

                            variants.append(
                                urljoin(base_url, next_line)
                            )

                            break

                    if len(variants) >= MAX_HLS_VARIANTS:
                        break

            if variants:

                for variant_url in variants:

                    if check_hls_playlist(
                        variant_url,
                        depth + 1
                    ):
                        return True

                return False

            segments = []

            for line in lines:

                if line.startswith("#"):
                    continue

                segments.append(
                    urljoin(base_url, line)
                )

                if len(segments) >= MAX_HLS_SEGMENTS:
                    break

            for segment_url in segments:

                if check_video_segment(segment_url):
                    return True

            return False

        except requests.RequestException:

            if intento < RETRIES:
                time.sleep(1)

    return False


# ==========================================
# COMPROBAR STREAM PRINCIPAL
# ==========================================

def check_stream(url):

    for intento in range(RETRIES + 1):

        try:

            path = urlparse(url).path.lower()

            if path.endswith(".m3u8"):

                if check_hls_playlist(url):
                    return True

                if intento < RETRIES:
                    time.sleep(1)

                continue

            with requests.get(
                url,
                headers=HEADERS,
                timeout=TIMEOUT,
                stream=True,
                allow_redirects=True
            ) as response:

                if response.status_code not in (200, 206):

                    raise requests.RequestException(
                        f"HTTP {response.status_code}"
                    )

                content_type = response.headers.get(
                    "Content-Type", ""
                ).lower()

                if "text/html" in content_type:
                    return False

                primer_bloque = next(
                    response.iter_content(chunk_size=1024),
                    b""
                )

                if not primer_bloque:

                    raise requests.RequestException(
                        "Respuesta vacía"
                    )

                if primer_bloque.lstrip(
                    b"\xef\xbb\xbf \r\n\t"
                ).startswith(b"#EXTM3U"):

                    comprobar_hls = True

                elif "mpegurl" in content_type:

                    comprobar_hls = True

                else:

                    comprobar_hls = False

            if comprobar_hls:

                return check_hls_playlist(url)

            return True

        except requests.RequestException:

            if intento < RETRIES:
                time.sleep(1)

    return False


# ==========================================
# ELIMINAR DUPLICADOS
# ==========================================

def remove_duplicates(channels):

    seen = set()
    result = []

    for extinf, url in channels:

        url = url.strip()

        if url and url not in seen:

            seen.add(url)
            result.append((extinf, url))

    return result


# ==========================================
# CREAR TEXTO M3U
# ==========================================

def playlist_text(channels):

    lines = ["#EXTM3U"]

    for extinf, url in channels:

        lines.append(extinf)
        lines.append(url)

    return "\n".join(lines) + "\n"


# ==========================================
# ESTADISTICAS DE LOGOS
# ==========================================

def logo_statistics(country, channels):

    logo_urls = []
    channels_with_logo = 0

    for extinf, url in channels:

        match = re.search(
            r'\btvg-logo="([^"]*)"',
            extinf,
            re.IGNORECASE
        )

        if match and match.group(1).strip():

            channels_with_logo += 1
            logo_urls.append(match.group(1).strip())

    missing_logos = len(channels) - channels_with_logo

    unique_logos = list(set(logo_urls))

    print(
        f"{country}: comprobando "
        f"{len(unique_logos)} direcciones de logos..."
    )

    logo_results = {}

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:

        futures = {
            executor.submit(check_logo, logo): logo
            for logo in unique_logos
        }

        for future in as_completed(futures):

            logo = futures[future]

            try:
                logo_results[logo] = future.result()

            except Exception:
                logo_results[logo] = False

    valid_logos = sum(logo_results.values())

    broken_logos = len(unique_logos) - valid_logos

    print("")
    print(f"===== LOGOS {country} =====")
    print(f"Canales con logo: {channels_with_logo}")
    print(f"Canales sin logo: {missing_logos}")
    print(f"Direcciones comprobadas: {len(unique_logos)}")
    print(f"Logos correctos: {valid_logos}")
    print(f"Logos con errores: {broken_logos}")
    print("===========================")
    print("")

    return {
        "with_logo": channels_with_logo,
        "without_logo": missing_logos,
        "valid": valid_logos,
        "broken": broken_logos
    }


# ==========================================
# IDENTIFICAR PRO TV
# ==========================================

def is_protv(extinf):

    name = extinf.split(",", 1)[-1].strip()

    return bool(PROTV_NAME_PATTERN.fullmatch(name))


# ==========================================
# ACTUALIZAR PAÍS
# ==========================================

def update_country(country, logo_map):

    all_channels = []

    for url in SOURCES[country]:

        content = download_playlist(url)

        if content is None:

            print(f"No se pudo descargar una fuente de {country}.")
            print("Se cancela la actualización.")

            return None

        all_channels.extend(parse_playlist(content))

    # ----------------------------------
    # SELECCIONAR UN SOLO PRO TV
    # ----------------------------------

    if country == "RO":

        old_protv = [
            channel for channel in all_channels
            if is_protv(channel[0])
        ]

        other_channels = [
            channel for channel in all_channels
            if not is_protv(channel[0])
        ]

        selected_protv = None

        print("Comprobando nuevo enlace de Pro TV...")

        if check_stream(PROTV_NEW_URL):

            selected_protv = (
                '#EXTINF:-1 tvg-name="Pro TV" '
                'group-title="RUMANIA",Pro TV',
                PROTV_NEW_URL
            )

            print("Pro TV: nuevo enlace activo.")

        else:

            print("Nuevo enlace no disponible. Probando IPTV-org...")

            for old_channel in old_protv:

                if check_stream(old_channel[1]):

                    selected_protv = old_channel
                    print("Pro TV: respaldo IPTV-org activo.")
                    break

        if selected_protv:

            other_channels.append(selected_protv)

        else:

            print("ATENCIÓN: no funciona ninguno de los enlaces de Pro TV.")

        all_channels = other_channels

    # ----------------------------------
    # CONTINUAR ACTUALIZACIÓN NORMAL
    # ----------------------------------

    all_channels = remove_duplicates(all_channels)

    if not all_channels:

        print(f"No se encontraron canales para {country}.")

        return None

    all_channels = [
        (
            add_missing_logo(
                assign_group(extinf, country),
                logo_map
            ),
            url
        )
        for extinf, url in all_channels
    ]

    print(
        f"{country}: comprobando "
        f"{len(all_channels)} canales..."
    )

    results = [False] * len(all_channels)

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:

        futures = {
            executor.submit(check_stream, channel[1]): index
            for index, channel in enumerate(all_channels)
        }

        for future in as_completed(futures):

            index = futures[future]

            try:
                results[index] = future.result()

            except Exception:
                results[index] = False

    working = [
        channel
        for index, channel in enumerate(all_channels)
        if results[index]
    ]

    failed = len(all_channels) - len(working)

    print(
        f"{country}: {len(working)} activos, "
        f"{failed} sin respuesta."
    )

    logo_statistics(country, all_channels)

    minimum = max(1, int(len(all_channels) * 0.25))

    if len(working) < minimum:

        print(
            f"{country}: quedan solamente {len(working)} canales activos. "
            f"Mínimo necesario: {minimum}."
        )

        print("Se cancela la actualización.")

        return None

    return working


# ==========================================
# CREAR ARCHIVO TEMPORAL
# ==========================================

def write_temp_file(destination, content):

    directory = os.path.dirname(destination) or "."

    os.makedirs(directory, exist_ok=True)

    fd, temp_path = tempfile.mkstemp(
        prefix=".iptv_tmp_",
        dir=directory,
        text=True
    )

    try:

        with os.fdopen(
            fd,
            "w",
            encoding="utf-8",
            newline="\n"
        ) as file:

            file.write(content)

        return temp_path

    except Exception:

        try:
            os.remove(temp_path)

        except OSError:
            pass

        raise


# ==========================================
# GUARDAR LAS TRES LISTAS
# ==========================================

def save_all_playlists(country_lists, all_channels):

    os.makedirs(OUTPUT_DIR, exist_ok=True)

    files_to_save = {

        os.path.join(OUTPUT_DIR, "index-es.m3u"):
            playlist_text(country_lists["ES"]),

        os.path.join(OUTPUT_DIR, "index-ro.m3u"):
            playlist_text(country_lists["RO"]),

        os.path.join(OUTPUT_DIR, "index.m3u"):
            playlist_text(all_channels)
    }

    temp_files = {}
    backup_files = {}
    replaced = []

    rollback_ok = True
    success = False

    try:

        for destination, content in files_to_save.items():

            temp_files[destination] = write_temp_file(
                destination,
                content
            )

        for destination in files_to_save:

            if os.path.exists(destination):

                directory = os.path.dirname(destination) or "."

                fd, backup_path = tempfile.mkstemp(
                    prefix=".iptv_backup_",
                    dir=directory
                )

                os.close(fd)

                backup_files[destination] = backup_path

                shutil.copy2(destination, backup_path)

            else:

                backup_files[destination] = None

        for destination, temp_path in temp_files.items():

            os.replace(temp_path, destination)

            replaced.append(destination)

        success = True

        print(
            "Las tres listas M3U se han actualizado correctamente."
        )

        return True

    except Exception as error:

        print(f"Error guardando las listas: {error}")

        print("Intentando recuperar los archivos anteriores...")

        for destination in reversed(replaced):

            backup_path = backup_files.get(destination)

            try:

                if backup_path and os.path.exists(backup_path):

                    os.replace(backup_path, destination)

                    backup_files[destination] = None

                elif os.path.exists(destination):

                    os.remove(destination)

            except OSError as rollback_error:

                rollback_ok = False

                print(
                    f"No se pudo restaurar {destination}: "
                    f"{rollback_error}"
                )

        if rollback_ok:

            print(
                "Recuperación de archivos anteriores completada."
            )

        else:

            print(
                "ATENCIÓN: quedan copias de seguridad conservadas "
                "para intentar recuperar los archivos."
            )

        return False

    finally:

        for path in temp_files.values():

            try:

                if os.path.exists(path):
                    os.remove(path)

            except OSError:
                pass

        if success or rollback_ok:

            for path in backup_files.values():

                try:

                    if path and os.path.exists(path):
                        os.remove(path)

                except OSError:
                    pass


# ==========================================
# RESUMEN FINAL
# ==========================================

def final_statistics(country_lists, all_channels):

    print("")
    print("================================")
    print(" RESUMEN FINAL IPTV")
    print("================================")

    print(
        f"España: {len(country_lists['ES'])} canales activos"
    )

    print(
        f"Rumanía: {len(country_lists['RO'])} canales activos"
    )

    print(
        f"Total combinado: {len(all_channels)} canales activos"
    )

    print("================================")
    print("Actualización terminada.")
    print("================================")


# ==========================================
# PROGRAMA PRINCIPAL
# ==========================================

def main():

    print("Iniciando actualización de las listas IPTV...")

    logo_map = download_logo_map()

    country_lists = {}

    for country in ("ES", "RO"):

        channels = update_country(country, logo_map)

        if channels is None:

            print("Actualización cancelada.")
            print("Se conservan las listas anteriores.")

            return

        country_lists[country] = channels

    all_channels = remove_duplicates(
        country_lists["ES"] + country_lists["RO"]
    )

    if not all_channels:

        print("La lista combinada está vacía.")
        print("No se guarda ningún archivo.")

        return

    saved = save_all_playlists(
        country_lists,
        all_channels
    )

    if saved:

        final_statistics(
            country_lists,
            all_channels
        )


if __name__ == "__main__":
    main()
