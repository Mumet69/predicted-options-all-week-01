"""Sandbox entrypoint: copy PREDICTED.json to /output byte-for-byte.

The grading sandbox runs offline with no secrets; the only scored artifact
is the bind receipt, so this program does exactly one deterministic copy.
"""
import shutil
from pathlib import Path


def main() -> int:
    here = Path(__file__).resolve().parent
    src = next(p for p in (Path("/bot/PREDICTED.json"), here / "PREDICTED.json") if p.exists())
    out_dir = Path("/output") if Path("/output").is_dir() else here / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    data = src.read_bytes()
    (out_dir / "PREDICTED.json").write_bytes(data)
    print(f"copied {len(data)} bytes to {out_dir / 'PREDICTED.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
