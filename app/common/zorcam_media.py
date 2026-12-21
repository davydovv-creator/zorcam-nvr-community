"""Bounded MP4 box checks shared by the recorder and the archive transfer."""
import os
import struct


def complete_mp4(source, *, index_only=False):
    """Scan top-level boxes on the existing descriptor. Preserve the legacy recorder index check."""
    try:
        end = source.seek(0, os.SEEK_END)
        pos = 0
        index = media = False
        for _ in range(32):
            source.seek(pos)
            size, kind = struct.unpack(">I4s", source.read(8))
            if index_only and kind == b"moov":
                return True
            header = 8
            if size == 1:
                size, = struct.unpack(">Q", source.read(8))
                header = 16
            elif size == 0:
                size = end - pos
            if size < header or pos + size > end:
                return False
            if kind == b"moov" and size > header:
                index = True
            if kind == b"mdat" and size > header:
                media = True
            pos += size
            if pos == end:
                return media and index
        return False
    except struct.error:
        return False
    finally:
        source.seek(0)
