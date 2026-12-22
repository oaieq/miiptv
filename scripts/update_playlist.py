
import os
import re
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
TIMEOUT = 12
MAX_WORKERS = 20

os.makedirs(OUTPUT_DIR, exist_ok=True)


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


def check_stream(channel):
    info, url = channel

    try:
        response = requests.get(
            url,
            headers={"User-Agent": "VLC/3.0.20"},
            timeout=TIMEOUT,
            stream=True
        )

        content_type = response.headers.get(
            "Content-Type", ""
        ).lower()

        valid = (
            response.status_code in (200, 206)
            and (
                "mpegurl" in content_type
                or "video" in content_type
                or "octet-stream" in content_type
                or url.lower().endswith((".m3u8", ".ts"))
            )
        )

        response.close()

        if valid:
            return channel

    except requests.RequestException:
        pass

    return None


def update_country(country, sources):
    print(f"\nActualizando {country}...")

    all_channels = []

    for source in sources:
        content = download_playlist(source)
        all_channels.extend(parse_playlist(content))

    # Evitar duplicados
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
                working.append(result)

    # Guardar lista
    output_file = os.path.join(
        OUTPUT_DIR, f"index-{country.lower()}.m3u"
    )

    with open(output_file, "w", encoding="utf-8") as file:
        file.write("#EXTM3U\n")

        for info, url in working:
            file.write(f"{info}\n{url}\n")

    print(
        f"{country}: {len(working)} canales "
        f"válidos de {len(unique)} encontrados."
    )


def main():
    for country, sources in SOURCES.items():
        update_country(country, sources)


if __name__ == "__main__":
    main()
