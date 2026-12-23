"""Isolated Blender worker for local CS:GO portraits."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import uuid


ROOT = Path(__file__).resolve().parent


def prepare(row):
    source, model, portrait = map(Path, row)
    folder = model.parent
    try:
        if not valid(folder, model):
            if folder.exists():
                folder.rename(folder.with_name(f'{folder.name}.incomplete-{uuid.uuid4().hex}'))
            resource = f'cycles/legacy/{source.stem}/{source.name}'
            subprocess.run([ROOT / 'tools/cs2-assets.exe', source, resource, 'legacy_agent',
                            folder, model.name], check=True, creationflags=subprocess.CREATE_NO_WINDOW)
        if valid(folder, model):
            return str(model), str(portrait)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f'{source.stem}: {exc}', file=sys.stderr)


if __name__ == '__main__':
    sys.path.insert(0, str(ROOT.parent))
    from CS2_ASSET_MANAGER_FULL_V3.game_assets import _valid as valid
    from CS2_ASSET_MANAGER_FULL_V3.legacy_preview import render_all

    manifest = Path(sys.argv[sys.argv.index('--') + 1])
    try:
        rows = json.loads(manifest.read_bytes())
    finally:
        manifest.unlink(missing_ok=True)
    with ThreadPoolExecutor(max_workers=3) as pool:
        pairs = [pair for pair in pool.map(prepare, rows) if pair]
    if pairs:
        render_all(pairs)
