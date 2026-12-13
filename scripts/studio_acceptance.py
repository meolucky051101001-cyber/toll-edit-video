"""Run Studio browser acceptance against a real isolated backend.

Use backend/venv/Scripts/python.exe -B scripts/studio_acceptance.py.
All browser traffic is intercepted and sent to in-process FastAPI TestClient;
media import, project save/restore, render, and export use production code.
Artifacts are written under scratch/studio_backend_acceptance.
"""
from studio_backend_acceptance import run


if __name__ == "__main__":
    raise SystemExit(run())
