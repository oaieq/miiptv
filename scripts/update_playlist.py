import asyncio
import os
import re
import shutil
import tempfile
from urllib.parse import urljoin, urlparse

import aiohttp

# ==========================================
# CONFIGURACION
# ==========================================

SOURCES = {
    "ES": ["https://iptv-org.github.io/iptv/countries/es.m3u"],
    "RO": ["https://iptv-org.github.io/iptv/countries/ro.m3u"],
}

# Fuente adicional: se utiliza como respaldo para Rumanía.
# Si no está disponible, la actualización continúa con la fuente principal.
BACKUP_SOURCES = {
    "RO": ["https://live.hacks.tools/iptv/languages/ron.m3u"],
}

LOGOS_URL = "https://iptv-org.github.io/api/logos.json"
OUTPUT_DIR = "output"

TIMEOUT = 20
DOWNLOAD_TIMEOUT = 30
LOGO_TIMEOUT = 10

MAX_CONCURRENT_REQUESTS = 50
MAX_PER_HOST = 10
RETRIES = 2

MAX_HLS_VARIANTS = 3
MAX_HLS_SEGMENTS = 3
MAX_HLS_DEPTH = 2

HEADERS = {"User-Agent": "VLC/3.0.20 LibVLC/3.0.20"}


def parse_playlist(content):
    channels = []
    pending_info = None

    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            pending_info = line
        elif pending_info and not line.startswith("#"):
            if line.startswith(("http://", "https://")):
                channels.append((pending_info, line))
            pending_info = None

    return channels


def remove_duplicates(channels):
    seen = set()
    result = []
    for extinf, url in channels:
        url = url.strip()
        if url and url not in seen:
            seen.add(url)
            result.append((extinf, url))
    return result


def assign_group(extinf, country):
    group = "ESPAÑA" if country == "ES" else "RUMANIA"
    if re.search(r'group-title="[^"]*"', extinf):
        return re.sub(
            r'group-title="[^"]*"', f'group-title="{group}"',
            extinf, count=1
        )
    return extinf.replace(",", f' group-title="{group}",', 1)


def add_missing_logo(extinf, logo_map):
    existing = re.search(r'\btvg-logo="([^"]*)"', extinf, re.IGNORECASE)
    if existing and existing.group(1).strip():
        return extinf

    tvg_id = re.search(r'\btvg-id="([^"]*)"', extinf, re.IGNORECASE)
    if not tvg_id or not tvg_id.group(1).strip():
        return extinf

    channel_id = tvg_id.group(1).strip()
    if "@" in channel_id:
        channel, feed = channel_id.split("@", 1)
    else:
        channel, feed = channel_id, ""

    logo = logo_map.get((channel, feed)) or logo_map.get((channel, ""))
    if not logo:
        return extinf

    if existing:
        return extinf[:existing.start(1)] + logo + extinf[existing.end(1):]

    return extinf.replace(",", f' tvg-logo="{logo}",', 1)


def is_hls_playlist(content, content_type=""):
    return (
        content.lstrip("\ufeff \r\n\t").startswith("#EXTM3U")
        or "mpegurl" in content_type.lower()
    )


async def request_text(session, url, timeout):
    async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as response:
        response.raise_for_status()
        return await response.text(), response.headers.get("Content-Type", ""), str(response.url)


async def download_logo_map(session):
    for attempt in range(RETRIES + 1):
        try:
            async with session.get(
                LOGOS_URL,
                timeout=aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT)
            ) as response:
                response.raise_for_status()
                logos = await response.json(content_type=None)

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
                    item.get("format") != "SVG",
                )
                if key not in logo_map or priority < logo_map[key][0]:
                    logo_map[key] = (priority, url)

            result = {key: value[1] for key, value in logo_map.items()}
            print(f"Logos disponibles: {len(result)}")
            return result

        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            print(
                f"Error descargando logos "
                f"(intento {attempt + 1}/{RETRIES + 1}): {error}"
            )
            if attempt < RETRIES:
                await asyncio.sleep(2)

    print("No se pudo descargar la base de logos.")
    print("Se conservarán los logos originales.")
    return {}


async def download_playlist(session, url):
    for attempt in range(RETRIES + 1):
        try:
            content, _, _ = await request_text(session, url, DOWNLOAD_TIMEOUT)
            content = content.lstrip("\ufeff \r\n\t")
            if not content.startswith("#EXTM3U"):
                raise ValueError("La respuesta no contiene una cabecera M3U válida.")
            if not parse_playlist(content):
                raise ValueError("La lista M3U no contiene canales válidos.")
            return content

        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
            print(
                f"Error descargando {url} "
                f"(intento {attempt + 1}/{RETRIES + 1}): {error}"
            )
            if attempt < RETRIES:
                await asyncio.sleep(2)

    return None


async def check_logo(session, url, semaphore):
    if not url:
        return False

    for attempt in range(RETRIES + 1):
        try:
            async with semaphore:
                async with session.get(
                    url,
                    timeout=aiohttp.ClientTimeout(total=LOGO_TIMEOUT),
                    allow_redirects=True
                ) as response:
                    if response.status != 200:
                        raise aiohttp.ClientError(f"HTTP {response.status}")

                    content_type = response.headers.get("Content-Type", "").lower()
                    if "image/" not in content_type:
                        return False

                    data = await response.content.read(512)
                    return bool(data)

        except (aiohttp.ClientError, asyncio.TimeoutError):
            if attempt < RETRIES:
                await asyncio.sleep(1)

    return False


async def check_video_segment(session, url, semaphore):
    for attempt in range(RETRIES + 1):
        try:
            async with semaphore:
                async with session.get(
                    url,
                    timeout=aiohttp.ClientTimeout(total=TIMEOUT),
                    allow_redirects=True
                ) as response:
                    if response.status not in (200, 206):
                        raise aiohttp.ClientError(f"HTTP {response.status}")

                    content_type = response.headers.get("Content-Type", "").lower()
                    if "text/html" in content_type or "mpegurl" in content_type:
                        return False

                    data = await response.content.read(1024)
                    if not data:
                        raise aiohttp.ClientError("Segmento vacío")

                    if data.lstrip(b"\xef\xbb\xbf \r\n\t").startswith(b"#EXTM3U"):
                        return False
                    return True

        except (aiohttp.ClientError, asyncio.TimeoutError):
            if attempt < RETRIES:
                await asyncio.sleep(1)

    return False


async def check_hls_playlist(session, url, semaphore, depth=0):
    if depth > MAX_HLS_DEPTH:
        return False

    for attempt in range(RETRIES + 1):
        try:
            async with semaphore:
                content, content_type, base_url = await request_text(
                    session, url, TIMEOUT
                )

            if not is_hls_playlist(content, content_type):
                return False

            lines = [line.strip() for line in content.splitlines() if line.strip()]
            variants = []

            for index, line in enumerate(lines):
                if line.startswith("#EXT-X-STREAM-INF"):
                    for next_line in lines[index + 1:]:
                        if not next_line.startswith("#"):
                            variants.append(urljoin(base_url, next_line))
                            break
                    if len(variants) >= MAX_HLS_VARIANTS:
                        break

            if variants:
                checks = await asyncio.gather(*(
                    check_hls_playlist(session, variant, semaphore, depth + 1)
                    for variant in variants
                ))
                return any(checks)

            segments = [
                urljoin(base_url, line)
                for line in lines
                if not line.startswith("#")
            ][:MAX_HLS_SEGMENTS]

            if not segments:
                return False

            checks = await asyncio.gather(*(
                check_video_segment(session, segment, semaphore)
                for segment in segments
            ))
            return any(checks)

        except (aiohttp.ClientError, asyncio.TimeoutError):
            if attempt < RETRIES:
                await asyncio.sleep(1)

    return False


async def check_stream(session, url, semaphore):
    path = urlparse(url).path.lower()

    for attempt in range(RETRIES + 1):
        try:
            if path.endswith(".m3u8"):
                if await check_hls_playlist(session, url, semaphore):
                    return True
                if attempt < RETRIES:
                    await asyncio.sleep(1)
                continue

            async with semaphore:
                async with session.get(
                    url,
                    timeout=aiohttp.ClientTimeout(total=TIMEOUT),
                    allow_redirects=True
                ) as response:
                    if response.status not in (200, 206):
                        raise aiohttp.ClientError(f"HTTP {response.status}")

                    content_type = response.headers.get("Content-Type", "").lower()
                    if "text/html" in content_type:
                        return False

                    first_block = await response.content.read(1024)
                    if not first_block:
                        raise aiohttp.ClientError("Respuesta vacía")

                    looks_hls = (
                        first_block.lstrip(b"\xef\xbb\xbf \r\n\t").startswith(b"#EXTM3U")
                        or "mpegurl" in content_type
                    )

            if looks_hls:
                return await check_hls_playlist(session, url, semaphore)
            return True

        except (aiohttp.ClientError, asyncio.TimeoutError):
            if attempt < RETRIES:
                await asyncio.sleep(1)

    return False


async def logo_statistics(country, channels, session, semaphore):
    logo_urls = []
    channels_with_logo = 0

    for extinf, _ in channels:
        match = re.search(r'\btvg-logo="([^"]*)"', extinf, re.IGNORECASE)
        if match and match.group(1).strip():
            channels_with_logo += 1
            logo_urls.append(match.group(1).strip())

    missing_logos = len(channels) - channels_with_logo
    unique_logos = list(set(logo_urls))

    print(f"{country}: comprobando {len(unique_logos)} direcciones de logos...")

    results = await asyncio.gather(*(
        check_logo(session, logo, semaphore) for logo in unique_logos
    ))
    valid_logos = sum(results)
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
        "broken": broken_logos,
    }


async def update_country(country, logo_map, session, semaphore):
    all_channels = []

    # 1. Descargar las fuentes principales. Si falla una principal,
    # se cancela para proteger las listas que ya funcionan.
    for url in SOURCES[country]:
        content = await download_playlist(session, url)
        if content is None:
            print(f"No se pudo descargar una fuente principal de {country}.")
            print("Se cancela la actualización para proteger las listas anteriores.")
            return None

        found = parse_playlist(content)
        print(f"{country}: fuente principal: {len(found)} canales.")
        all_channels.extend(found)

    primary_count = len(all_channels)

    # 2. Descargar fuentes de respaldo. Si fallan, no se cancela el proceso.
    for url in BACKUP_SOURCES.get(country, []):
        content = await download_playlist(session, url)
        if content is None:
            print(f"{country}: la fuente de respaldo no está disponible; se continúa.")
            continue

        found = parse_playlist(content)
        print(f"{country}: fuente de respaldo: {len(found)} canales.")
        all_channels.extend(found)

    backup_count = len(all_channels) - primary_count
    print(
        f"{country}: total descargado: {len(all_channels)} "
        f"(principal: {primary_count}, respaldo: {backup_count})."
    )

    # La fuente principal tiene prioridad: al eliminar duplicados,
    # se conserva la primera aparición de cada URL.
    all_channels = remove_duplicates(all_channels)
    if not all_channels:
        print(f"No se encontraron canales para {country}.")
        return None

    all_channels = [
        (add_missing_logo(assign_group(extinf, country), logo_map), url)
        for extinf, url in all_channels
    ]

    print(f"{country}: comprobando {len(all_channels)} canales...")

    # El semáforo limita las conexiones simultáneas; gather conserva el orden.
    results = await asyncio.gather(*(
        check_stream(session, channel[1], semaphore)
        for channel in all_channels
    ))

    working = [
        channel for channel, is_working in zip(all_channels, results)
        if is_working
    ]
    failed = len(all_channels) - len(working)

    print(f"{country}: {len(working)} activos, {failed} sin respuesta.")

    await logo_statistics(country, all_channels, session, semaphore)

    minimum = max(1, int(len(all_channels) * 0.25))
    if len(working) < minimum:
        print(
            f"{country}: quedan solamente {len(working)} canales activos. "
            f"Mínimo necesario: {minimum}."
        )
        print("Se cancela la actualización.")
        return None

    return working


def playlist_text(channels):
    lines = ["#EXTM3U"]
    for extinf, url in channels:
        lines.extend((extinf, url))
    return "\n".join(lines) + "\n"


def write_temp_file(destination, content):
    directory = os.path.dirname(destination) or "."
    os.makedirs(directory, exist_ok=True)

    fd, temp_path = tempfile.mkstemp(
        prefix=".iptv_tmp_", dir=directory, text=True
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as file:
            file.write(content)
        return temp_path
    except Exception:
        try:
            os.remove(temp_path)
        except OSError:
            pass
        raise


def save_all_playlists(country_lists, all_channels):
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    files_to_save = {
        os.path.join(OUTPUT_DIR, "index-es.m3u"): playlist_text(country_lists["ES"]),
        os.path.join(OUTPUT_DIR, "index-ro.m3u"): playlist_text(country_lists["RO"]),
        os.path.join(OUTPUT_DIR, "index.m3u"): playlist_text(all_channels),
    }

    temp_files = {}
    backup_files = {}
    replaced = []
    rollback_ok = True
    success = False

    try:
        for destination, content in files_to_save.items():
            temp_files[destination] = write_temp_file(destination, content)

        for destination in files_to_save:
            if os.path.exists(destination):
                directory = os.path.dirname(destination) or "."
                fd, backup_path = tempfile.mkstemp(
                    prefix=".iptv_backup_", dir=directory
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
        print("Las tres listas M3U se han actualizado correctamente.")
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
                print(f"No se pudo restaurar {destination}: {rollback_error}")

        if rollback_ok:
            print("Recuperación de archivos anteriores completada.")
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


def final_statistics(country_lists, all_channels):
    print("")
    print("================================")
    print(" RESUMEN FINAL IPTV")
    print("================================")
    print(f"España: {len(country_lists['ES'])} canales activos")
    print(f"Rumanía: {len(country_lists['RO'])} canales activos")
    print(f"Total combinado: {len(all_channels)} canales activos")
    print("================================")
    print("Actualización terminada.")
    print("================================")


async def async_main():
    print("Iniciando actualización de las listas IPTV...")

    connector = aiohttp.TCPConnector(
        limit=MAX_CONCURRENT_REQUESTS,
        limit_per_host=MAX_PER_HOST,
        ttl_dns_cache=300,
    )
    timeout = aiohttp.ClientTimeout(total=TIMEOUT)
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)

    async with aiohttp.ClientSession(
        headers=HEADERS,
        connector=connector,
        timeout=timeout,
    ) as session:
        logo_map = await download_logo_map(session)
        country_lists = {}

        for country in ("ES", "RO"):
            channels = await update_country(
                country, logo_map, session, semaphore
            )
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

        if save_all_playlists(country_lists, all_channels):
            final_statistics(country_lists, all_channels)


if __name__ == "__main__":
    asyncio.run(async_main())
