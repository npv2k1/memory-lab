"""Takes one frame of a video as JPEG: ``python frame_reader.py PATH AT_MS``.

A process of its own, run by ``video.extract_frame``, so that a hostile or broken file can at worst kill or
hang this one. Writes the time the frame was taken at, a newline and the JPEG.
"""

from __future__ import annotations

import sys

NO_OPENCV = 3
MAX_PIXELS = 8192 * 4320  # an 8K frame; decoding holds width x height x 3 bytes


def main(path: str, at_ms: int) -> int:
    try:
        import cv2  # comes with the docling extra of the deployed image
    except ImportError:
        return NO_OPENCV
    capture = cv2.VideoCapture(path, cv2.CAP_FFMPEG)
    try:
        pixels = capture.get(cv2.CAP_PROP_FRAME_WIDTH) * capture.get(cv2.CAP_PROP_FRAME_HEIGHT)
        if not 0 < pixels <= MAX_PIXELS:
            return 1
        for time_ms in dict.fromkeys((at_ms, 0)):
            capture.set(cv2.CAP_PROP_POS_MSEC, time_ms)
            found, frame = capture.read()
            if found:
                encoded, buffer = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 92])
                if encoded:
                    sys.stdout.buffer.write(b"%d\n" % time_ms + buffer.tobytes())
                    return 0
    finally:
        capture.release()
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], int(sys.argv[2])))
