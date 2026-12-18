"""Optional sync of the lines spoken on a Moonstone call. Hermes runs the call itself."""

import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
if __package__:
    from .locking import locked
else:
    # Hermes's dashboard loads calls.py directly by path, outside the agent package.
    import importlib.util
    _spec = importlib.util.spec_from_file_location("moonstone_locking", Path(__file__).with_name("locking.py"))
    _locking = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_locking)
    locked = _locking.locked

MAX_LINES = 2000
MAX_TEXT = 4000
MAX_ID = 128


def _bounded_id(value):
    return value.strip() if isinstance(value, str) and 0 < len(value.strip()) <= MAX_ID else None


class Records:
    """One bounded private file per chat in the called profile."""

    def __init__(self, home):
        self.dir = Path(home) / "moonstone-calls"

    def _file(self, session):
        # Session ids come from the request: hashed, so none can name a path.
        return self.dir / (hashlib.sha256(session.encode("utf-8")).hexdigest()[:40] + ".json")

    def _read(self, file):
        try:
            if file.is_symlink():
                return {}
            value = json.loads(file.read_text(encoding="utf-8"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError, UnicodeError):
            return {}

    def read(self, session):
        session = _bounded_id(session)
        if session is None:
            raise ValueError("session")
        file = self._file(session)
        if not file.exists():
            return {"lines": []}
        with locked(file):
            return {"lines": self._read(file).get("lines") or []}

    def add(self, value):
        session, call = _bounded_id(value.get("session")), _bounded_id(value.get("call"))
        if session is None or call is None:
            raise ValueError("session and call")
        entry, text, at = _bounded_id(value.get("entry")), value.get("text"), value.get("at")
        if entry is None or not isinstance(text, str) or not text.strip() or not isinstance(value.get("person"), bool):
            raise ValueError("line")
        # A time JSON can say but not hold (inf) would make the whole record unreadable.
        at = float(at) if isinstance(at, (int, float)) and not isinstance(at, bool) and 0 < at < 1e11 else time.time()
        item = {"call": call, "entry": entry, "person": value["person"], "text": text[:MAX_TEXT], "at": at}
        file = self._file(session)
        self.dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with locked(file):
            record = self._read(file)
            items = record.get("lines") or []
            if any(line.get("call") == call and line.get("entry") == entry for line in items):
                return False
            record = {"lines": (items + [item])[-MAX_LINES:]}
            fd, temp = tempfile.mkstemp(prefix=".moonstone-", dir=self.dir)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    json.dump(record, out, ensure_ascii=False, separators=(",", ":"))
                os.replace(temp, file)  # mkstemp creates a 0600 file on POSIX.
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
        return True
