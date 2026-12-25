name: Actualizar IPTV

on:
  schedule:
    - cron: "0 */6 * * *"
  workflow_dispatch:

permissions:
  contents: write

# Evitar ejecuciones simultáneas
concurrency:
  group: actualizar-iptv-${{ github.ref }}
  cancel-in-progress: false

jobs:
  update:
    runs-on: ubuntu-latest

    steps:
      - name: Descargar repositorio
        uses: actions/checkout@v4
        with:
          fetch-depth: 0

      - name: Preparar Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Instalar dependencias
        run: |
          python -m pip install --upgrade pip
          pip install -r requirements.txt

      - name: Ejecutar actualizador IPTV
        run: python scripts/update_playlist.py

      - name: Guardar listas actualizadas
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"

          git add output/

          if git diff --cached --quiet; then
            echo "No hay cambios en las listas."
            exit 0
          fi

          git commit -m "Actualizar listas IPTV"

          git pull --rebase origin "$GITHUB_REF_NAME"

          git push origin HEAD:"$GITHUB_REF_NAME"
