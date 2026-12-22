
import os
import re
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

# =====================================
# CONFIGURACION
# =====================================

SOURCES = {
    "ES": [
        "https://iptv-org.github.io/iptv/countries/es.m3u"
    ],
    "RO": [
        "https://iptv-org.github.io/iptv/countries/ro.m3u"
    ]
}

OUTPUT_DIR = "output"
TIMEOUT = 12
MAX_WORKERS = 20

os.makedirs(OUTPUT_DIR, exist_ok=True)


# =====================================
# DESCARGAR LISTAS
# =====================================

def download_playlist(url):
    try:
        response = requests.get(
            url,
            timeout=30,
            headers={"User-Agent": "Mozilla/5.0"}
        )
        response.raise_for_status()
        return response.text

    except requests.RequestException as error:
        print(f"Error descargando {url}: {error}")
        return ""


# =====================================
# LEER CANALES
# =====================================

def parse_playlist(content):
    lines = content.splitlines()
    channels = []
    current_info = None

    for line in lines:
        line = line.strip()

        if line.startswith("#EXTINF:"):
            current_info = line

        elif line and not line.startswith("#") and current_info:
            channels.append((current_info, line))
            current_info = None

    return channels


# =====================================
# ASIGNAR GRUPO
# =====================================

def assign_group(info, country):
    group = "ESPAÑA" if country == "ES" else "RUMANIA"

    if re.search(r'group-title="[^"]*"', info):
        info = re.sub(
            r'group-title="[^"]*"',
            f'group-title="{group}"',
            info
        )
    else:
        info = info.replace(
            ",",
            f' group-title="{group}",',
            1
        )

    return info


# =====================================
# COMPROBAR ENLACES
# =====================================

def check_stream(channel):
    info, url = channel

    try:
        response = requests.get(
            url,
            headers={"User-Agent": "VLC/3.0.20"},
            timeout=TIMEOUT,
            stream=True
        )

        valid = response.status_code in (200, 206)
        response.close()

        if valid:
            return channel

    except requests.RequestException:
        pass

    return None


# =====================================
# ACTUALIZAR PAIS
# =====================================

def update_country(country, sources):
    print(f"\nActualizando {country}...")

    all_channels = []

    for source in sources:
        content = download_playlist(source)
        all_channels.extend(parse_playlist(content))

    # Eliminar duplicados
    unique = list(dict.fromkeys(all_channels))

    working = []

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = [
            executor.submit(check_stream, channel)
            for channel in unique
        ]

        for future in as_completed(futures):
            result = future.result()

            if result:
                info, url = result
                info = assign_group(info, country)
                working.append((info, url))

    # Guardar lista individual
    output_file = os.path.join(
        OUTPUT_DIR,
        f"index-{country.lower()}.m3u"
    )

    save_playlist(output_file, working)

    print(
        f"{country}: {len(working)} canales "
        f"válidos de {len(unique)} encontrados."
    )

    return working


# =====================================
# GUARDAR LISTA
# =====================================

def save_playlist(filename, channels):
    with open(filename, "w", encoding="utf-8") as file:
        file.write("#EXTM3U\n")

        for info, url in channels:
            file.write(f"{info}\n{url}\n")


# =====================================
# PROGRAMA PRINCIPAL
# =====================================

def main():
    all_working = []

    # Actualizar España y Rumanía
    for country, sources in SOURCES.items():
        working = update_country(country, sources)
        all_working.extend(working)

    # Crear lista conjunta
    output_file = os.path.join(OUTPUT_DIR, "index.m3u")
    save_playlist(output_file, all_working)

    print("\nActualización terminada.")
    print(f"Total de canales conjuntos: {len(all_working)}")


if __name__ == "__main__":
    main()
