# polymarket-desk

Polymarket US weather desk scripts.

GitHub Actions runs `python scan.py --source github-actions` on the hour. That workflow does not place orders.

Secrets stay in repository Settings, under Secrets and Actions: `POLYMARKET_KEY_ID` and `POLYMARKET_SECRET_KEY`. The credentials file is not in this repository.

Included scripts: `scan.py`, `place.py`, `act.py`, `status.py`, `who.py`, `cli_model.py`, `deskguard.py`, and `paper_score.py`.
