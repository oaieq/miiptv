import os
import re
import time
import requests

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

OUTPUT_DIR = "output"
TIMEOUT = 20
MAX_WORKERS = 20
RETRIES = 2

HEADERS = {
    "User-Agent": "VLC/3.0.20",
    "Accept": "*/*"
}

os.makedirs(OUTPUT_DIR, exist_ok=True)


# ==========================================
# DESCARGAR LISTAS
# ==========================================

def download_playlist(url):
    for attempt in range(RETRIES + 1):
        try:
            response = requests.get(
                url,
                timeout=30,
                headers=HEADERS
            )
            response.raise_for_status()
            return response.text

        except requests.RequestException as error:
            print(
                f"Error descargando lista "
                f"(intento {attempt + 1}): {error}"
            )
            if attempt < RETRIES:
                time.sleep(2)

    return ""


# ==========================================
# LEER CANALES M3U
# ==========================================

def parse_playlist(content):
    channels = []
    current_info = None

    for line in content.splitlines():
        line = line.strip()

        if line.startswith("#EXTINF:"):
            current_info = line

        elif line and not line.startswith("#") and current_info:
            channels.append((current_info, line))
            current_info = None

    return channels


# ==========================================
# ASIGNAR GRUPO
# ==========================================

def assign_group(info, country):
    group = "ESPAÑA" if country == "ES" else "RUMANIA"

    if re.search(r'group-title="[^"]*"', info):
        info = re.sub(
            r'group-title="[^"]*"',
            f'group-title="{group}"',
            info
        )

    elif re.search(r'group-title=[^, ]+', info):
        info = re.sub(
            r'group-title=[^, ]+',
            f'group-title="{group}"',
            info
        )

    else:
        info = info.replace(
            "#EXTINF:",
            f'#EXTINF:'
        )
        comma = info.find(",")
        if comma != -1:
            info = (
                info[:comma]
                + f' group-title="{group}"'
                + info[comma:]
            )

    return info


# ==========================================
# COMPROBAR ENLACES
# ==========================================

def check_stream(channel):
    info, url = channel

    for attempt in range(RETRIES + 1):
        response = None

        try:
            response = requests.get(
                url,
                headers=HEADERS,
                timeout=TIMEOUT,
                stream=True,
                allow_redirects=True
            )

            valid = response.status_code in (200, 206)

            if valid:
                return channel

        except requests.RequestException:
            pass

        finally:
            if response is not None:
                response.close()

        if attempt < RETRIES:
            time.sleep(1)

    return None


# ==========================================
# ELIMINAR DUPLICADOS
# ==========================================

def remove_duplicates(channels):
    unique = []
    seen = set()

    for info, url in channels:
        key = url.strip()

        if key not in seen:
            seen.add(key)
            unique.append((info, url))

    return unique


# ==========================================
# GUARDAR LISTA M3U
# ==========================================

def save_playlist(filename, channels):
    with open(filename, "w", encoding="utf-8") as file:
        file.write("#EXTM3U\n")

        for info, url in channels:
            file.write(f"{info}\n")
            file.write(f"{url}\n")


# ==========================================
# ACTUALIZAR CADA PAIS
# ==========================================

def update_country(country, sources):
    print(f"\nActualizando {country}...")

    all_channels = []

    for source in sources:
        content = download_playlist(source)

        if content:
            found = parse_playlist(content)
            print(f"Fuente descargada: {len(found)} canales")
            all_channels.extend(found)
        else:
            print(f"No se pudo descargar: {source}")

    downloaded = len(all_channels)
    unique = remove_duplicates(all_channels)

    working = []
    failed = 0

    print(f"Canales encontrados: {downloaded}")
    print(f"Canales sin duplicar: {len(unique)}")
    print("Comprobando enlaces...")

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [
            executor.submit(check_stream, channel)
            for channel in unique
        ]

        for future in as_completed(futures):
            try:
                result = future.result()

                if result:
                    info, url = result
                    info = assign_group(info, country)
                    working.append((info, url))
                else:
                    failed += 1

            except Exception as error:
                failed += 1
                print(f"Error comprobando canal: {error}")

    # Guardar lista individual
    output_file = os.path.join(
        OUTPUT_DIR,
        f"index-{country.lower()}.m3u"
    )

    save_playlist(output_file, working)

    print(f"\nResumen {country}:")
    print(f"Encontrados: {downloaded}")
    print(f"Duplicados eliminados: {downloaded - len(unique)}")
    print(f"Enlaces válidos: {len(working)}")
    print(f"Enlaces descartados: {failed}")
    print(f"Archivo guardado: {output_file}")

    return working


# ==========================================
# PROGRAMA PRINCIPAL
# ==========================================

def main():
    all_working = []

    print("================================")
    print(" ACTUALIZADOR IPTV")
    print("================================")

    for country, sources in SOURCES.items():
        working = update_country(country, sources)
        all_working.extend(working)

    # Eliminar duplicados de la lista conjunta
    all_working = remove_duplicates(all_working)

    # Guardar lista conjunta
    combined_file = os.path.join(
        OUTPUT_DIR,
        "index.m3u"
    )

    save_playlist(combined_file, all_working)

    print("\n================================")
    print(" ACTUALIZACION FINAL")
    print("================================")
    print(f"Total de canales: {len(all_working)}")
    print("Lista conjunta: output/index.m3u")
    print("Actualizacion terminada.")


if __name__ == "__main__":
    main()
