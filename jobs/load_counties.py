"""Loads the streets of every county that was switched on. Started from the admin page; the daily scheduler finishes the rest."""
from shared.areas import load_pending
from shared.runs import job_main

if __name__ == "__main__":
    job_main("load_counties", load_pending)
