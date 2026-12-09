name: Compute evidence (第二期 成绩单)

# Backtest of every rule on the whole history of every index (handoff §8.11–8.12). Heavier than the daily runs, so weekly.
on:
  schedule:
    # GitHub uses UTC. 12:00 UTC Sunday = 20:00 Beijing Sunday (markets closed, the week's data complete).
    - cron: '0 12 * * 0'
  workflow_dispatch:        # "Run workflow" button for manual runs

permissions:
  contents: write           # needed to save data/evidence.json and data/evidence/

concurrency:
  group: fetch-valuation    # same group as the daily workflow: never runs at the same time, so pushes do not collide
  cancel-in-progress: false

jobs:
  evidence:
    runs-on: ubuntu-latest
    timeout-minutes: 130                # 15 + 60 + 45 minutes of steps at most (v18_14)
    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-python@v5
        with:
          python-version: '3.12'

      # Intermediate data (fund NAV histories, 申万 constituents) live in the Actions cache, not in the repository: they are
      # rebuilt every week anyway, and committing them made the git history grow by megabytes a week.
      - name: Restore the intermediate data (Actions cache)
        uses: actions/cache@v4
        with:
          path: |
            data/history/fund_nav
            data/history/sw_members.json
            data/history/yuebao.json
            data/history/evidence_px
          key: fund-intermediate-${{ github.run_id }}
          restore-keys: |
            fund-intermediate-

      - name: Check fund holdings (weekly; daily only in report windows)
        timeout-minutes: 15                # the script itself stops starting new codes after 12 minutes
        continue-on-error: true            # the map below still runs with the previous holdings
        env:
          HOLDINGS_MODE: weekly
        run: python scripts/fetch_holdings.py

      - name: "Map each fund to an index (第三期: tracked index, R², holdings look-through, NAV history)"
        timeout-minutes: 60                # a full first run takes ≈ 25–30 min; the script stops starting new funds after 50 min and saves
        continue-on-error: true            # the evidence below still runs with last week's map
        run: python scripts/fetch_funds.py map

      - name: Compute evidence (rule comparison, event studies, grades)
        timeout-minutes: 45                # the script itself stops starting new indices after 40 minutes (v1.5.2; was 25)
        run: python scripts/fetch_evidence.py

      - name: Save the evidence
        if: always()
        run: |
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          # stop tracking the intermediate files once (they stay on disk for the cache)
          git rm -r -q --cached --ignore-unmatch data/history/fund_nav data/history/sw_members.json
          for f in data/evidence.json data/evidence data/funds_map.json data/holdings.json; do if [ -e "$f" ]; then git add "$f"; fi; done
          if git diff --cached --quiet; then echo "No evidence changes to save."; else
            git commit -m "Update evidence $(date -u +%F)" && git pull --rebase --quiet && git push; fi
