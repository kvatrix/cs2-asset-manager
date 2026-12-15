"""Windows keeps loaded DLLs mapped until Blender exits. Load a versioned copy."""
import ctypes
import hashlib
import os
from pathlib import Path
import tempfile


def library(name):
    source = Path(__file__).with_name(name)
    if os.name != 'nt':
        return ctypes.CDLL(str(source))
    data = source.read_bytes()
    folder = Path(os.environ.get('LOCALAPPDATA') or tempfile.gettempdir()) / 'CS2AssetManagerV3' / 'runtime'
    target = folder / hashlib.sha256(data).hexdigest() / name
    if not target.is_file() or target.read_bytes() != data:
        target.parent.mkdir(exist_ok=True, parents=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
            tmp.write(data)
        try:
            Path(tmp.name).replace(target)
        except PermissionError:
            # Another Blender instance may already have loaded this build.
            if not target.is_file() or target.read_bytes() != data:
                raise
        finally:
            Path(tmp.name).unlink(missing_ok=True)
    return ctypes.CDLL(str(target))
