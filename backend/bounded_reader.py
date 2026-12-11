"""Keep document OCR below the service memory limit; fail closed and retry."""
import subprocess
import time
import logging
from pathlib import Path

log = logging.getLogger(__name__)


def resident_mb(process='self'):
    try:
        for line in Path('/proc/'+str(process)+'/status').read_text().splitlines():
            if line.startswith('VmRSS:'):
                return int(line.split()[1])//1024
    except (OSError, ValueError):
        pass
    return 0


def memory_pressure():
    try:
        root = Path('/sys/fs/cgroup')
        limit = (root / 'memory.max').read_text().strip()
        if limit == 'max':
            return False
        used = int((root / 'memory.current').read_text())
        # Inactive file cache is reclaimable by the kernel, unlike anonymous
        # OCR tensors. Counting it as resident work stopped healthy readers.
        try:
            stats = dict(line.split() for line in (root / 'memory.stat').read_text().splitlines())
            used -= min(used, max(0, int(stats.get('inactive_file', 0))))
        except (OSError, ValueError):
            pass  # conservative fallback when accounting is unavailable
        return used >= int(limit) - 80 * 1024 * 1024
    except (OSError, ValueError):
        return False


def run_reader(command, payload, env, timeout=150):
    # Upload clients and image buffers can leave free arenas resident in glibc.
    # Return them before adding the bounded OCR child to the same cgroup.
    import gc
    import sys
    gc.collect()
    if sys.platform == 'linux':
        import ctypes
        try:
            ctypes.CDLL(None).malloc_trim(0)
        except (AttributeError, OSError):
            pass
    if memory_pressure():
        log.warning('ocr_memory_pressure parent_mb=%d child_mb=0', resident_mb())
        raise RuntimeError('reader_memory_pressure')
    # File-backed stdin/stdout avoid an extra pipe thread holding document bytes.
    import tempfile
    with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as output:
        source.write(payload); source.seek(0)
        if isinstance(payload, bytearray):
            payload.clear()
            gc.collect()
            if sys.platform == 'linux':
                try:ctypes.CDLL(None).malloc_trim(0)
                except (AttributeError, OSError):pass
        process = subprocess.Popen(command, stdin=source, stdout=output,
            stderr=subprocess.DEVNULL, env=env)
        deadline = time.monotonic() + timeout
        try:
            while process.poll() is None:
                if memory_pressure():
                    log.warning('ocr_memory_pressure parent_mb=%d child_mb=%d', resident_mb(), resident_mb(process.pid))
                    raise RuntimeError('reader_memory_pressure')
                if time.monotonic() >= deadline:
                    raise TimeoutError('reader_timeout')
                time.sleep(.05)
            if process.returncode:
                raise RuntimeError('reader_failed')
            output.seek(0)
            result = output.read(16001)
            if len(result) > 16000:
                raise ValueError('reader_output_limit')
            return result
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()

