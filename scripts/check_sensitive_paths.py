"""Reject staged runtime data and secret-bearing files."""

from pathlib import PurePosixPath
from subprocess import check_output


def is_sensitive(path: str) -> bool:
    name = PurePosixPath(path).name.lower()
    if name in {".env.example", ".env.sample", ".env.template"}:
        return False
    if name == ".env" or name.startswith(".env.") or name.endswith(".env"):
        return True
    if name in {"settings.local.json", "credentials.json", "secrets.yml", "secrets.yaml"}:
        return True
    if name.endswith((".pem", ".key", ".p12", ".pfx")):
        return True
    return name.endswith((".db", ".sqlite", ".sqlite3", ".db.bak")) or name.endswith(
        tuple(f"{db}-{sidecar}" for db in (".db", ".sqlite", ".sqlite3") for sidecar in ("wal", "shm", "journal"))
    )


def main() -> int:
    paths = check_output(["git", "ls-files", "-z"]).decode("utf-8", errors="surrogateescape")
    blocked = [path for path in paths.split("\0") if path and is_sensitive(path)]
    for path in blocked:
        print(f"Sensitive runtime file is tracked: {path!r}")
    return int(bool(blocked))


if __name__ == "__main__":
    raise SystemExit(main())
