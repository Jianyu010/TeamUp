"""Commands that stand in for a real one and record each call as a JSON line."""

# Two calls can append at the same moment. A Windows append seeks to the end and then
# writes, so without the lock one line can overwrite the other. Windows releases the
# lock if the process is killed. Appending needs no lock on Linux or macOS.
APPEND = r'''import json, sys, time

def append(path, row):
    line = json.dumps(row) + "\n"
    if sys.platform != "win32":
        with open(path, "a", encoding="utf-8") as log:
            log.write(line)
        return
    import msvcrt
    with open(f"{path}.lock", "a+b") as lock:
        while True:
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                time.sleep(0.01)
        try:
            with open(path, "a", encoding="utf-8") as log:
                log.write(line)
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)

'''
# Stands in for osascript: records each desktop notice instead of showing it.
RECORDER = APPEND + "append(sys.argv[1], [time.time(), *sys.argv[2:]])\n"
