import os
import re
import time
import shutil
import tempfile
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

# CONFIGURACIÓN
SOURCES = {
    "ES": [
        "https://iptv-org.github.io/iptv/countries/es.m3u"
    ],
    "RO": [
        "https://iptv-org.github.io/iptv/countries/ro.m3u"
    ]
}

OUTPUT_DIR = "output"
TIMEOUT = 20
DOWNLOAD_TIMEOUT = 30
MAX_WORKERS = 20
RETRIES = 2

HEADERS = {
    "User-Agent": "VLC/3.0.20 LibVLC/3.0.20"
}


def download_playlist(url):
    for intento in range(RETRIES + 1):
        try:
            response = requests.get(
                url,
                timeout=DOWNLOAD_TIMEOUT,
                headers=HEADERS
            )
            response.raise_for_status()

            contenido = response.text.lstrip("\ufeff \r\n\t")

            if not contenido.startswith("#EXTM3U"):
                raise ValueError("La respuesta no contiene una cabecera M3U válida.")

            if not parse_playlist(contenido):
                raise ValueError("La lista M3U no contiene canales válidos.")

            return contenido

        except (requests.RequestException, ValueError) as error:
            print(
                f"Error descargando {url} "
                f"(intento {intento + 1}/{RETRIES + 1}): {error}"
            )

            if intento < RETRIES:
                time.sleep(2)

    return None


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
        "#EXTINF:",
        f'#EXTINF: group-title="{group}",',
        1
    )


def check_stream(url):
    for intento in range(RETRIES + 1):
        response = None

        try:
            response = requests.get(
                url,
                headers=HEADERS,
                timeout=TIMEOUT,
                stream=True,
                allow_redirects=True
            )

            if response.status_code in (200, 206):
                primer_bloque = next(
                    response.iter_content(chunk_size=1024),
                    b""
                )

                if primer_bloque:
                    return True

        except requests.RequestException:
            pass

        finally:
            if response is not None:
                response.close()

        if intento < RETRIES:
            time.sleep(1)

    return False


def remove_duplicates(channels):
    seen = set()
    result = []

    for extinf, url in channels:
        url = url.strip()

        if url and url not in seen:
            seen.add(url)
            result.append((extinf, url))

    return result


def playlist_text(channels):
    lines = ["#EXTM3U"]

    for extinf, url in channels:
        lines.append(extinf)
        lines.append(url)

    return "\n".join(lines) + "\n"


def update_country(country):
    all_channels = []

    for url in SOURCES[country]:
        content = download_playlist(url)

        if content is None:
            print(f"No se pudo descargar una fuente de {country}.")
            print("Se cancela la actualización.")
            return None

        all_channels.extend(parse_playlist(content))

    all_channels = remove_duplicates(all_channels)

    if not all_channels:
        print(f"No se encontraron canales para {country}.")
        return None

    all_channels = [
        (assign_group(extinf, country), url)
        for extinf, url in all_channels
    ]

    print(f"{country}: comprobando {len(all_channels)} canales...")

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

    minimum = max(1, int(len(all_channels) * 0.25))

    if len(working) < minimum:
        print(
            f"{country}: quedan solamente {len(working)} canales activos. "
            f"Mínimo necesario: {minimum}."
        )
        print("Se cancela la actualización.")
        return None

    return working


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
        # Preparar todos los archivos nuevos.
        for destination, content in files_to_save.items():
            temp_files[destination] = write_temp_file(
                destination,
                content
            )

        # Crear copias de seguridad.
        for destination in files_to_save:
            if os.path.exists(destination):
                directory = os.path.dirname(destination) or "."

                fd, backup_path = tempfile.mkstemp(
                    prefix=".iptv_backup_",
                    dir=directory
                )
                os.close(fd)

                # Registrar inmediatamente para poder limpiarlo
                # incluso si la copia falla.
                backup_files[destination] = backup_path

                shutil.copy2(destination, backup_path)

            else:
                backup_files[destination] = None

        # Sustituir los archivos.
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

                print(
                    f"No se pudo restaurar {destination}: "
                    f"{rollback_error}"
                )

        if rollback_ok:
            print("Recuperación de archivos anteriores completada.")
        else:
            print(
                "ATENCIÓN: quedan copias de seguridad conservadas "
                "para intentar recuperar los archivos."
            )

        return False

    finally:
        # Limpiar archivos temporales que no se hayan utilizado.
        for path in temp_files.values():
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass

        # Borrar copias de seguridad solo cuando sea seguro.
        if success or rollback_ok:
            for path in backup_files.values():
                try:
                    if path and os.path.exists(path):
                        os.remove(path)
                except OSError:
                    pass


def main():
    print("Iniciando actualización de las listas IPTV...")

    country_lists = {}

    for country in ("ES", "RO"):
        channels = update_country(country)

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

    save_all_playlists(country_lists, all_channels)


if __name__ == "__main__":
    main()
