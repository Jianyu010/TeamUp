"""Throwaway: collect finished orphans while the command runs."""
p = "scripts/ci/limited_step.py"
s = open(p).read()
a = "            code = child.wait(timeout=limit)\n"
assert s.count(a) == 1
s = s.replace(a, """            deadline = time.monotonic() + limit
            while True:
                pid, status = os.waitpid(-1, os.WNOHANG)
                if pid == child.pid:
                    code = child.returncode = os.waitstatus_to_exitcode(status)
                    break
                if not pid:
                    if time.monotonic() >= deadline:
                        raise subprocess.TimeoutExpired(command, limit)
                    time.sleep(0.05)
""")
open(p, "w").write(s)
