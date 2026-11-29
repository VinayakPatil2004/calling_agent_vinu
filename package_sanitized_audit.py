import os
import zipfile
from pathlib import Path

WORKSPACE = Path(r"d:\calling agent  vinu\calling_agent_vinu")
ARTIFACT_DIR_PRIMARY = Path(r"C:\Users\wakad\.gemini\antigravity\brain\4f1a3889-1812-4f37-9b45-b6e037f66cd0")
ARTIFACT_DIR_LEGACY = Path(r"C:\Users\wakad\.gemini\antigravity\brain\594ee60f-fc68-4ea8-8769-cc35dc01114d")
OUT_ZIP_LOCAL = WORKSPACE / "citylinc_production_audit_complete.zip"

EXCLUDED_EXTS = {".db", ".sqlite", ".sqlite3", ".wav", ".mp3", ".ogg", ".webm", ".m4a", ".flac", ".pyc"}
EXCLUDED_NAMES = {".env", ".git", "__pycache__", ".pytest_cache", ".venv", "venv", ".idea", ".vscode"}
EXCLUDED_DIRS = {"live_debug", "node_modules"}

def should_exclude(rel_path_str: str, file_name: str) -> bool:
    rel_path = rel_path_str.replace("\\", "/")
    if file_name in EXCLUDED_NAMES:
        return True
    if any(file_name.endswith(ext) for ext in EXCLUDED_EXTS):
        return True
    parts = rel_path.split("/")
    if any(p in EXCLUDED_NAMES or p in EXCLUDED_DIRS for p in parts):
        return True
    if file_name.startswith(".env") and file_name not in (".env.example", ".env.staging.example"):
        return True
    return False

def make_archive(zip_path: Path):
    count = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        # Include root files
        root_files = [
            "requirements.txt",
            "requirements-base.txt",
            "requirements-webrtc.txt",
            "requirements-redis.txt",
            "requirements-test.txt",
            "requirements-prod.txt",
            "requirements-audio-fallbacks.txt",
            "pytest.ini",
            "Dockerfile",
            "docker-compose.staging.yml",
            ".dockerignore",
            ".env.staging.example",
            "rag.md",
            "AUDIT_README.md",
            "brain_working.md"
        ]
        for rf in root_files:
            p = WORKSPACE / rf
            if p.exists():
                zf.write(p, rf)
                count += 1

        # Walk specific safe directories: backend, data, tests, scripts
        for target_dir in ["backend", "data", "tests", "scripts"]:
            base_dir = WORKSPACE / target_dir
            if not base_dir.exists():
                continue
            for root, dirs, files in os.walk(base_dir):
                dirs[:] = [d for d in dirs if d not in EXCLUDED_NAMES and d not in EXCLUDED_DIRS]
                for f in files:
                    full_p = Path(root) / f
                    rel_p = full_p.relative_to(WORKSPACE)
                    rel_str = str(rel_p)
                    if should_exclude(rel_str, f):
                        continue
                    zf.write(full_p, rel_str)
                    count += 1
    print(f"Created {zip_path} with {count} sanitized files ({zip_path.stat().st_size / 1024 / 1024:.2f} MB)")

if __name__ == "__main__":
    for art_dir in [ARTIFACT_DIR_PRIMARY, ARTIFACT_DIR_LEGACY]:
        art_dir.mkdir(parents=True, exist_ok=True)
        make_archive(art_dir / "citylinc_production_audit_complete.zip")
        make_archive(art_dir / "citylinc_production_audit.zip")
    make_archive(OUT_ZIP_LOCAL)
    make_archive(WORKSPACE / "citylinc_production_audit.zip")
