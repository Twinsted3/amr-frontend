"""Lossless diagnostic files for a single independent controller process."""
import gzip
import json
from pathlib import Path
import struct
import threading


class Stream:
    """Keep the existing bytes and record cadence. Only closed streams can be audited."""

    def __init__(self, path, mirror, number=None):
        self.path = path
        if path.exists():
            raise FileExistsError(path)
        self.number = number
        self.gz = gzip.open(str(path) + ".gz", "xb", compresslevel=3)
        try:
            self.raw = path.open("xb", buffering=0) if mirror else None
        except BaseException:
            self.gz.close()
            raise
        self.size = 0
        self.records = 0
        self.lock = threading.Lock()
        self.failed = False

    def write(self, value):
        with self.lock:
            try:
                if self.number is None:
                    block = value.encode("utf8")
                    self.records += block.count(b"\n")
                else:
                    block = value
                    if not self.size:
                        if block != struct.pack("<4sI", b"RKT1", self.number):
                            raise ValueError("wrong position stream header")
                    elif len(block) != 24:
                        raise ValueError("partial position record")
                    else:
                        self.records += 1
                if self.raw is not None and self.raw.write(block) != len(block):
                    raise OSError("short diagnostic copy")
                if self.gz.write(block) != len(block):
                    raise OSError("short gzip write")
                self.size += len(block)
                if self.number is not None and self.records % 64 == 0:
                    self.gz.flush()
            except BaseException:
                self.failed = True
                raise
        return len(value)

    def flush(self):
        with self.lock:
            try:
                self.gz.flush()
                if self.raw is not None:
                    self.raw.flush()
            except BaseException:
                self.failed = True
                raise

    def close(self):
        with self.lock:
            try:
                self.gz.close()
            finally:
                if self.raw is not None:
                    self.raw.close()


class TraceArchive:
    def __init__(self, directory, motion, first, count, mirror):
        self.root = Path(directory).resolve().parent
        self.first = first
        self.count = count
        self.mirror = mirror
        self.files = {}
        if (
            Path(directory).is_symlink()
            or Path(directory).resolve() != self.root / "tracks"
            or (Path(motion).resolve() != self.root / f"motion-{first-1}.jsonl")
        ):
            raise ValueError("expected the isolated shift paths")
        self.motion = self.open(Path(motion).resolve())

    def open(self, path, number=None):
        stream = Stream(path, self.mirror, number)
        self.files[path.relative_to(self.root).as_posix()] = stream
        return stream

    def track(self, number):
        if not self.first <= number < self.first + self.count:
            raise ValueError("vehicle outside the recorded group")
        return self.open(self.root / "tracks" / f"V{number}.bin", number)

    def finish(self):
        errors = []
        for name, stream in self.files.items():
            try:
                stream.close()
            except OSError:
                errors.append(name)
            if stream.failed or not stream.records:
                errors.append(name)
        if errors or len(self.files) != self.count + 1:
            raise OSError(f"incomplete recorded streams: {errors}")
        streams = {
            name: dict(records=s.records, bytes=s.size, compressed=Path(str(s.path) + ".gz").stat().st_size)
            for name, s in self.files.items()
        }
        with (self.root / f"archive-{self.first-1}.json").open("x", encoding="utf8") as output:
            json.dump(
                dict(mirror=self.mirror, first=self.first, count=self.count, streams=streams),
                output,
                indent=2,
            )
