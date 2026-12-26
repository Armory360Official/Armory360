name: Daily Evike sync
on:
  schedule:
    - cron: "0 6 * * *"  # daily 06:00 UTC
  workflow_dispatch:

permissions:
  contents: write

jobs:
  sync:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Install deps
        run: pip install requests beautifulsoup4 lxml

      - name: Run sync
        env:
          ZYTE_API_KEY: ${{ secrets.ZYTE_API_KEY }}
        run: python sync_evike.py

      - name: Commit changes
        run: |
          git config user.name "github-actions"
          git config user.email "github-actions@github.com"
          git add catalog.json
          git diff --cached --quiet || git commit -m "Daily Evike catalog sync"
          git push
