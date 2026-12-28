import asyncio
import os
import re
import shutil
import tempfile
import time

from urllib.parse import parse_qs, unquote, urljoin, urlparse

import aiohttp


# ============================================================
# CONFIGURACION
# ============================================================

SOURCES = {
    "ES": [
        "https://iptv-org.github.io/iptv/countries/es.m3u"
    ],
    "RO": [
        "https://iptv-org.github.io/iptv/countries/ro.m3u"
    ],
}

BACKUP_SOURCES = {
    "RO": [
        "https://live.hacks.tools/iptv/languages/ron.m3u"
    ],
}

LOGOS_URL = "https://iptv-org.github.io/api/logos.json"

OUTPUT_DIR = "output"

TIMEOUT = 25
DOWNLOAD_TIMEOUT = 30
LOGO_TIMEOUT = 10
DIAGNOSTIC_TIMEOUT = 15

MAX_CONCURRENT_REQUESTS = 50
MAX_PER_HOST = 10

RETRIES = 3

MAX_HLS_VARIANTS = 3
MAX_HLS_SEGMENTS = 5
MAX_HLS_DEPTH = 2

MAX_PLAYLIST_BYTES = 256 * 1024

HEADERS = {
    "User-Agent": "VLC/3.0.20 LibVLC/3.0.20"
}


# ============================================================
# CANALES PARA DIAGNOSTICO
# ============================================================

TARGET_CHANNELS = {
    "HBO 2": ("hbo2",),
    "HBO 3": ("hbo3",),
    "HBO": ("hbo",),
    "PRO TV": ("protv",),
    "Film Cafe": ("filmcafe",),
}


def normalize_channel_name(extinf):
    name = extinf.split(",", 1)[-1].lower()

    replacements = {
        "é": "e",
        "ă": "a",
        "â": "a",
        "ș": "s",
        "ş": "s",
        "ț": "t",
        "ţ": "t",
    }

    for old, new in replacements.items():
        name = name.replace(old, new)

    return re.sub(r"[^a-z0-9]", "", name)


def identify_target(extinf):
    name = normalize_channel_name(extinf)

    # Los nombres específicos se comprueban primero.
    rules = [
        ("HBO 2", ("hbo2",)),
        ("HBO 3", ("hbo3",)),
        ("Film Cafe", ("filmcafe",)),
        ("PRO TV", ("protv",)),
        ("HBO", ("hbo",)),
    ]

    for channel, aliases in rules:
        for alias in aliases:
            if name.startswith(alias):
                return channel

    return None


# ============================================================
# PARSEAR LISTAS M3U
# ============================================================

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


# ============================================================
# GRUPOS
# ============================================================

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


# ============================================================
# LOGOS
# ============================================================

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

    channel, feed = (
        channel_id.split("@", 1)
        if "@" in channel_id
        else (channel_id, "")
    )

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


# ============================================================
# DETECCION HLS
# ============================================================

def is_hls_playlist(content, content_type=""):
    return (
        content.lstrip("\ufeff \r\n\t").startswith("#EXTM3U")
        or "mpegurl" in content_type.lower()
    )


def is_proxy_hls_url(url):
    parsed = urlparse(url)

    if parsed.path.lower().endswith(".m3u8"):
        return False

    return any(
        ".m3u8" in unquote(value).lower()
        for values in parse_qs(parsed.query).values()
        for value in values
    )


def is_hls_url(url):
    parsed = urlparse(url)

    return (
        parsed.path.lower().endswith(".m3u8")
        or is_proxy_hls_url(url)
    )


# ============================================================
# PETICIONES HTTP
# ============================================================

async def request_text(session, url, timeout):
    async with session.get(
        url,
        timeout=aiohttp.ClientTimeout(total=timeout),
        allow_redirects=True
    ) as response:

        response.raise_for_status()

        return (
            await response.text(errors="replace"),
            response.headers.get("Content-Type", ""),
            str(response.url)
        )


# ============================================================
# DESCARGAR LOGOS
# ============================================================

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
                    item.get("format") != "SVG"
                )

                if key not in logo_map or priority < logo_map[key][0]:
                    logo_map[key] = (priority, url)

            result = {
                key: value[1]
                for key, value in logo_map.items()
            }

            print(f"Logos disponibles: {len(result)}")
            return result

        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            ValueError
        ) as error:

            print(
                f"Error descargando logos "
                f"(intento {attempt + 1}/{RETRIES + 1}): {error}"
            )

            if attempt < RETRIES:
                await asyncio.sleep(2)

    print("No se pudo descargar la base de logos.")
    print("Se conservarán los logos originales.")

    return {}


# ============================================================
# DESCARGAR LISTAS
# ============================================================

async def download_playlist(session, url):
    for attempt in range(RETRIES + 1):
        try:
            content, _, _ = await request_text(
                session,
                url,
                DOWNLOAD_TIMEOUT
            )

            content = content.lstrip("\ufeff \r\n\t")

            if not content.startswith("#EXTM3U") or not parse_playlist(content):
                raise ValueError(
                    "La respuesta no contiene una lista M3U válida."
                )

            return content

        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            ValueError
        ) as error:

            print(
                f"Error descargando {url} "
                f"(intento {attempt + 1}/{RETRIES + 1}): {error}"
            )

            if attempt < RETRIES:
                await asyncio.sleep(2)

    return None


# ============================================================
# COMPROBAR LOGOS
# ============================================================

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
                        raise aiohttp.ClientError(
                            f"HTTP {response.status}"
                        )

                    content_type = response.headers.get(
                        "Content-Type", ""
                    ).lower()

                    if "image/" not in content_type:
                        return False

                    return bool(
                        await response.content.read(512)
                    )

        except (
            aiohttp.ClientError,
            asyncio.TimeoutError
        ):
            if attempt < RETRIES:
                await asyncio.sleep(1)

    return False


# ============================================================
# COMPROBAR SEGMENTOS DE VIDEO
# ============================================================

async def check_video_segment(session, url, semaphore):
    for attempt in range(RETRIES + 1):
        try:
            async with semaphore:
                async with session.get(
                    url,
                    timeout=aiohttp.ClientTimeout(total=TIMEOUT),
                    allow_redirects=True,
                    headers={"Range": "bytes=0-1023"}
                ) as response:

                    if response.status not in (200, 206):
                        raise aiohttp.ClientError(
                            f"HTTP {response.status}"
                        )

                    content_type = response.headers.get(
                        "Content-Type", ""
                    ).lower()

                    if (
                        "text/html" in content_type
                        or "mpegurl" in content_type
                    ):
                        return False

                    data = await response.content.read(1024)

                    if not data:
                        return False

                    if data.lstrip(
                        b"\xef\xbb\xbf \r\n\t"
                    ).startswith(b"#EXTM3U"):
                        return False

                    return True

        except (
            aiohttp.ClientError,
            asyncio.TimeoutError
        ):
            if attempt < RETRIES:
                await asyncio.sleep(1)

    return False


# ============================================================
# COMPROBAR HLS
# ============================================================

async def check_hls_playlist(
    session,
    url,
    semaphore,
    depth=0
):
    if depth > MAX_HLS_DEPTH:
        return "dudoso"

    for attempt in range(RETRIES + 1):
        try:
            async with semaphore:
                content, content_type, base_url = await request_text(
                    session,
                    url,
                    TIMEOUT
                )

            if not is_hls_playlist(content, content_type):
                return "caido"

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
                results = await asyncio.gather(
                    *(
                        check_hls_playlist(
                            session,
                            variant,
                            semaphore,
                            depth + 1
                        )
                        for variant in variants
                    )
                )

                if "activo" in results:
                    return "activo"

                return "dudoso"

            segments = [
                urljoin(base_url, line)
                for line in lines
                if not line.startswith("#")
            ][:MAX_HLS_SEGMENTS]

            if not segments:
                return "dudoso"

            checks = await asyncio.gather(
                *(
                    check_video_segment(
                        session,
                        segment,
                        semaphore
                    )
                    for segment in segments
                )
            )

            return "activo" if any(checks) else "dudoso"

        except aiohttp.ClientResponseError as error:
            if error.status in (404, 410):
                return "caido"

            if (
                error.status in (401, 403, 408, 429)
                or error.status >= 500
            ):
                return "dudoso"

            if attempt < RETRIES:
                await asyncio.sleep(1)

        except (
            aiohttp.ClientError,
            asyncio.TimeoutError
        ):
            if attempt < RETRIES:
                await asyncio.sleep(1)

    return "dudoso"


# ============================================================
# COMPROBAR CANALES
# ============================================================

async def check_stream(session, url, semaphore):
    if is_hls_url(url):
        return await check_hls_playlist(
            session,
            url,
            semaphore
        )

    for attempt in range(RETRIES + 1):
        try:
            async with semaphore:
                async with session.get(
                    url,
                    timeout=aiohttp.ClientTimeout(total=TIMEOUT),
                    allow_redirects=True,
                    headers={"Range": "bytes=0-1023"}
                ) as response:

                    if response.status in (404, 410):
                        return "caido"

                    if (
                        response.status in (401, 403, 408, 429)
                        or response.status >= 500
                    ):
                        return "dudoso"

                    if response.status not in (200, 206):
                        raise aiohttp.ClientError(
                            f"HTTP {response.status}"
                        )

                    content_type = response.headers.get(
                        "Content-Type", ""
                    ).lower()

                    if "text/html" in content_type:
                        return "caido"

                    first_block = await response.content.read(1024)

                    if not first_block:
                        raise aiohttp.ClientError(
                            "Respuesta vacía"
                        )

                    looks_hls = (
                        first_block.lstrip(
                            b"\xef\xbb\xbf \r\n\t"
                        ).startswith(b"#EXTM3U")
                        or "mpegurl" in content_type
                    )

            if looks_hls:
                return await check_hls_playlist(
                    session,
                    url,
                    semaphore
                )

            return "activo"

        except (
            aiohttp.ClientError,
            asyncio.TimeoutError
        ):
            if attempt < RETRIES:
                await asyncio.sleep(1)

    return "dudoso"


# ============================================================
# DIAGNOSTICO DE VELOCIDAD CORREGIDO
# ============================================================

async def timed_request(session, url):
    start = time.perf_counter()

    timeout = aiohttp.ClientTimeout(
        total=DIAGNOSTIC_TIMEOUT,
        connect=8,
        sock_read=8
    )

    async with session.get(
        url,
        timeout=timeout,
        allow_redirects=True,
        headers={"Range": "bytes=0-262143"}
    ) as response:

        ttfb = time.perf_counter() - start
        response.raise_for_status()

        content_type = response.headers.get(
            "Content-Type", ""
        )

        final_url = str(response.url)

        # Lee el primer bloque sin esperar a descargar
        # una cantidad fija de datos de un stream infinito.
        first_data = await response.content.readany()

        is_playlist = (
            first_data.lstrip(
                b"\xef\xbb\xbf \r\n\t"
            ).startswith(b"#EXTM3U")
            or "mpegurl" in content_type.lower()
            or urlparse(final_url).path.lower().endswith(".m3u8")
        )

        data = bytearray(first_data)

        if is_playlist:
            # Las playlists HLS suelen ser pequeñas.
            # Se leen por bloques y con un límite.
            while len(data) < MAX_PLAYLIST_BYTES:
                chunk = await response.content.readany()

                if not chunk:
                    break

                remaining = MAX_PLAYLIST_BYTES - len(data)
                data.extend(chunk[:remaining])

        elapsed = time.perf_counter() - start

        content = ""

        if is_playlist:
            content = data.decode(
                "utf-8",
                errors="replace"
            )

        return {
            "status": response.status,
            "ttfb": ttfb,
            "elapsed": elapsed,
            "content": content,
            "content_type": content_type,
            "final_url": final_url,
            "received": len(data),
            "is_playlist": is_playlist
        }


def select_best_variant(lines, base_url):
    variants = []

    for index, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue

        bandwidth_match = re.search(
            r"(?:AVERAGE-)?BANDWIDTH=(\d+)",
            line
        )

        bandwidth = (
            int(bandwidth_match.group(1))
            if bandwidth_match
            else 0
        )

        resolution_match = re.search(
            r"RESOLUTION=(\d+)x(\d+)",
            line
        )

        resolution = (
            resolution_match.group(0)
            if resolution_match
            else "desconocida"
        )

        for following in lines[index + 1:]:
            if following and not following.startswith("#"):
                variants.append({
                    "url": urljoin(base_url, following),
                    "bandwidth": bandwidth,
                    "resolution": resolution
                })
                break

    if not variants:
        return None

    # Se selecciona una variante representativa.
    return max(
        variants,
        key=lambda item: item["bandwidth"]
    )


async def measure_first_segment(session, segment_url):
    start = time.perf_counter()

    timeout = aiohttp.ClientTimeout(
        total=DIAGNOSTIC_TIMEOUT,
        connect=8,
        sock_read=8
    )

    try:
        async with session.get(
            segment_url,
            timeout=timeout,
            allow_redirects=True,
            headers={"Range": "bytes=0-1023"}
        ) as response:

            ttfb = time.perf_counter() - start

            if response.status not in (200, 206):
                return {
                    "status": response.status,
                    "ttfb": ttfb,
                    "elapsed": time.perf_counter() - start,
                    "received": 0,
                    "error": f"HTTP {response.status}"
                }

            data = await response.content.readany()

            elapsed = time.perf_counter() - start

            return {
                "status": response.status,
                "ttfb": ttfb,
                "elapsed": elapsed,
                "received": len(data),
                "error": None
            }

    except Exception as error:
        return {
            "status": "ERROR",
            "ttfb": None,
            "elapsed": time.perf_counter() - start,
            "received": 0,
            "error": str(error)
        }


async def diagnose_hls(session, url, depth=0):
    if depth > 1:
        print("Límite de variantes alcanzado.")
        return

    try:
        result = await timed_request(
            session,
            url
        )

        print(f"HTTP playlist: {result['status']}")
        print(f"TTFB playlist: {result['ttfb']:.2f} s")
        print(f"Tiempo respuesta: {result['elapsed']:.2f} s")
        print(f"Datos recibidos: {result['received']} bytes")

        if not result["is_playlist"]:
            print("La respuesta no es una playlist HLS.")
            print("Content-Type:", result["content_type"])
            return

        lines = [
            line.strip()
            for line in result["content"].splitlines()
            if line.strip()
        ]

        variant = select_best_variant(
            lines,
            result["final_url"]
        )

        if variant:
            print("Playlist maestra detectada.")
            print("Resolución:", variant["resolution"])
            print("Ancho de banda:", variant["bandwidth"])

            await diagnose_hls(
                session,
                variant["url"],
                depth + 1
            )

            return

        segments = [
            urljoin(result["final_url"], line)
            for line in lines
            if not line.startswith("#")
        ]

        if not segments:
            print("No se encontraron segmentos de vídeo.")
            return

        print("Midiendo primer segmento...")

        segment = await measure_first_segment(
            session,
            segments[0]
        )

        print("HTTP segmento:", segment["status"])

        if segment["ttfb"] is not None:
            print(f"TTFB segmento: {segment['ttfb']:.2f} s")

        print(f"Tiempo segmento: {segment['elapsed']:.2f} s")
        print(f"Datos recibidos: {segment['received']} bytes")

        if segment["error"]:
            print("Error:", segment["error"])

    except Exception as error:
        print(
            f"Error HLS: {type(error).__name__}: {error}"
        )


async def probe_channel(session, channel, url):
    print("\n" + "=" * 55)
    print(f"DIAGNOSTICO: {channel}")
    print("=" * 55)

    print("URL:", url)

    try:
        result = await timed_request(
            session,
            url
        )

        print("Estado HTTP:", result["status"])
        print(f"TTFB inicial: {result['ttfb']:.2f} s")
        print(f"Tiempo respuesta: {result['elapsed']:.2f} s")

        print(
            "Servidor final:",
            urlparse(result["final_url"]).netloc
        )

        print("Tipo de contenido:", result["content_type"])

        if result["is_playlist"]:
            print("Formato: HLS")

            lines = [
                line.strip()
                for line in result["content"].splitlines()
                if line.strip()
            ]

            variant = select_best_variant(
                lines,
                result["final_url"]
            )

            if variant:
                print(
                    "Variante seleccionada:",
                    variant["resolution"]
                )

                await diagnose_hls(
                    session,
                    variant["url"]
                )

            else:
                segments = [
                    urljoin(result["final_url"], line)
                    for line in lines
                    if not line.startswith("#")
                ]

                if segments:
                    segment = await measure_first_segment(
                        session,
                        segments[0]
                    )

                    print(
                        "HTTP primer segmento:",
                        segment["status"]
                    )

                    if segment["ttfb"] is not None:
                        print(
                            f"TTFB primer segmento: "
                            f"{segment['ttfb']:.2f} s"
                        )

                    print(
                        f"Tiempo primer segmento: "
                        f"{segment['elapsed']:.2f} s"
                    )

                    print(
                        f"Bytes recibidos: "
                        f"{segment['received']}"
                    )

                    if segment["error"]:
                        print("Error:", segment["error"])

                else:
                    print("No se encontraron segmentos.")

        else:
            print("La respuesta no parece una playlist HLS.")
            print("Bytes recibidos:", result["received"])

    except Exception as error:
        print(
            f"ERROR {channel}: "
            f"{type(error).__name__}: {error}"
        )

    print("=" * 55)


async def diagnose_target_channels(channels, session):
    print("\n")
    print("#" * 60)
    print("INICIANDO DIAGNOSTICO DE CANALES")
    print("#" * 60)

    found = set()

    for extinf, url in channels:
        target = identify_target(extinf)

        if not target:
            continue

        found.add(target)

        await probe_channel(
            session,
            target,
            url
        )

    print("\nRESUMEN DE CANALES:")

    for channel in TARGET_CHANNELS:
        if channel in found:
            print(f"[ENCONTRADO] {channel}")
        else:
            print(f"[NO ENCONTRADO] {channel}")

    print("\nFIN DEL DIAGNOSTICO")
    print("#" * 60)


# ============================================================
# ESTADISTICAS DE LOGOS
# ============================================================

async def logo_statistics(
    country,
    channels,
    session,
    semaphore
):
    logo_urls = []
    channels_with_logo = 0

    for extinf, _ in channels:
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

    results = await asyncio.gather(
        *(
            check_logo(
                session,
                logo,
                semaphore
            )
            for logo in unique_logos
        )
    )

    valid_logos = sum(results)
    broken_logos = len(unique_logos) - valid_logos

    print(f"\n===== LOGOS {country} =====")
    print(f"Canales con logo: {channels_with_logo}")
    print(f"Canales sin logo: {missing_logos}")
    print(f"Direcciones comprobadas: {len(unique_logos)}")
    print(f"Logos correctos: {valid_logos}")
    print(f"Logos con errores: {broken_logos}")
    print("===========================\n")

    return {
        "with_logo": channels_with_logo,
        "without_logo": missing_logos,
        "valid": valid_logos,
        "broken": broken_logos
    }


# ============================================================
# ACTUALIZAR PAIS
# ============================================================

async def update_country(
    country,
    logo_map,
    session,
    semaphore
):
    all_channels = []

    # Fuentes principales
    for url in SOURCES[country]:
        content = await download_playlist(
            session,
            url
        )

        if content is None:
            print(
                f"No se pudo descargar una fuente principal de {country}."
            )

            print(
                "Se cancela la actualización para proteger las listas anteriores."
            )

            return None

        found = parse_playlist(content)

        print(
            f"{country}: fuente principal: "
            f"{len(found)} canales."
        )

        all_channels.extend(found)

    primary_count = len(all_channels)

    # Fuentes de respaldo
    for url in BACKUP_SOURCES.get(country, []):
        content = await download_playlist(
            session,
            url
        )

        if content is None:
            print(
                f"{country}: la fuente de respaldo no está disponible."
            )
            continue

        found = parse_playlist(content)

        print(
            f"{country}: fuente de respaldo: "
            f"{len(found)} canales."
        )

        all_channels.extend(found)

    backup_count = len(all_channels) - primary_count

    print(
        f"{country}: total descargado: {len(all_channels)} "
        f"(principal: {primary_count}, respaldo: {backup_count})."
    )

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

    # Diagnóstico de los canales solicitados.
    if country == "RO":
        await diagnose_target_channels(
            all_channels,
            session
        )

    print(
        f"{country}: comprobando "
        f"{len(all_channels)} canales..."
    )

    results = await asyncio.gather(
        *(
            check_stream(
                session,
                channel[1],
                semaphore
            )
            for channel in all_channels
        )
    )

    active = [
        channel
        for channel, status in zip(all_channels, results)
        if status == "activo"
    ]

    doubtful = [
        channel
        for channel, status in zip(all_channels, results)
        if status == "dudoso"
    ]

    failed = sum(
        status == "caido"
        for status in results
    )

    # Se conservan TODOS los canales descargados.
    # La comprobación solo informa del estado; no elimina canales.
    retained = list(all_channels)

    print(
        f"{country}: {len(active)} activos, "
        f"{len(doubtful)} dudosos, "
        f"{failed} caídos. "
        f"Se conservan {len(retained)} canales."
    )

    await logo_statistics(
        country,
        all_channels,
        session,
        semaphore
    )

    minimum = max(
        1,
        int(len(all_channels) * 0.25)
    )

    if len(retained) < minimum:
        print(
            f"{country}: quedan solamente "
            f"{len(retained)} canales conservables."
        )

        print(f"Mínimo necesario: {minimum}.")
        print("Se cancela la actualización.")

        return None

    return retained


# ============================================================
# GENERAR LISTAS
# ============================================================

def playlist_text(channels):
    lines = ["#EXTM3U"]

    for extinf, url in channels:
        lines.extend((extinf, url))

    return "\n".join(lines) + "\n"


# ============================================================
# ARCHIVOS TEMPORALES
# ============================================================

def write_temp_file(destination, content):
    directory = os.path.dirname(destination) or "."

    os.makedirs(
        directory,
        exist_ok=True
    )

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


# ============================================================
# GUARDAR LISTAS CON COPIA DE SEGURIDAD
# ============================================================

def save_all_playlists(
    country_lists,
    all_channels
):
    os.makedirs(
        OUTPUT_DIR,
        exist_ok=True
    )

    files_to_save = {
        os.path.join(
            OUTPUT_DIR,
            "index-es.m3u"
        ): playlist_text(country_lists["ES"]),

        os.path.join(
            OUTPUT_DIR,
            "index-ro.m3u"
        ): playlist_text(country_lists["RO"]),

        os.path.join(
            OUTPUT_DIR,
            "index.m3u"
        ): playlist_text(all_channels),
    }

    temp_files = {}
    backup_files = {}
    replaced = []

    rollback_ok = True
    success = False

    try:
        # Crear temporales
        for destination, content in files_to_save.items():
            temp_files[destination] = write_temp_file(
                destination,
                content
            )

        # Copias de seguridad
        for destination in files_to_save:
            if os.path.exists(destination):
                directory = os.path.dirname(destination) or "."

                fd, backup_path = tempfile.mkstemp(
                    prefix=".iptv_backup_",
                    dir=directory
                )

                os.close(fd)

                backup_files[destination] = backup_path

                shutil.copy2(
                    destination,
                    backup_path
                )

            else:
                backup_files[destination] = None

        # Sustituir archivos
        for destination, temp_path in temp_files.items():
            os.replace(
                temp_path,
                destination
            )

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
                    os.replace(
                        backup_path,
                        destination
                    )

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
            print("Recuperación de archivos anteriores completada.")
        else:
            print("ATENCIÓN: quedan copias de seguridad conservadas.")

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


# ============================================================
# ESTADISTICAS FINALES
# ============================================================

def final_statistics(
    country_lists,
    all_channels
):
    print("\n================================")
    print(" RESUMEN FINAL IPTV")
    print("================================")

    print(
        f"España: {len(country_lists['ES'])} "
        f"canales conservados"
    )

    print(
        f"Rumanía: {len(country_lists['RO'])} "
        f"canales conservados"
    )

    print(
        f"Total combinado: {len(all_channels)} "
        f"canales conservados"
    )

    print("================================")
    print("Actualización terminada.")
    print("================================")


# ============================================================
# PROGRAMA PRINCIPAL
# ============================================================

async def async_main():
    print("Iniciando actualización de las listas IPTV...")

    connector = aiohttp.TCPConnector(
        limit=MAX_CONCURRENT_REQUESTS,
        limit_per_host=MAX_PER_HOST,
        ttl_dns_cache=300
    )

    timeout = aiohttp.ClientTimeout(
        total=TIMEOUT
    )

    semaphore = asyncio.Semaphore(
        MAX_CONCURRENT_REQUESTS
    )

    async with aiohttp.ClientSession(
        headers=HEADERS,
        connector=connector,
        timeout=timeout
    ) as session:

        logo_map = await download_logo_map(session)

        country_lists = {}

        for country in ("ES", "RO"):
            channels = await update_country(
                country,
                logo_map,
                session,
                semaphore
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
            print(
                "La lista combinada está vacía. "
                "No se guarda ningún archivo."
            )
            return

        if save_all_playlists(
            country_lists,
            all_channels
        ):
            final_statistics(
                country_lists,
                all_channels
            )


if __name__ == "__main__":
    asyncio.run(async_main())
