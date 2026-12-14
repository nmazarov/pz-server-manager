"""Host and process measurements shared by Qt and FastAPI."""
import time
import psutil


def snapshot(pid):
    ram = psutil.virtual_memory()
    result = dict(cpu=psutil.cpu_percent(), vps_ram_percent=ram.percent,
                  vps_ram_used_gb=round((ram.total - ram.available) / 2**30, 1),
                  vps_ram_total_gb=round(ram.total / 2**30, 1),
                  uptime=None, server_ram_mb=0)
    if pid:
        try:
            process = psutil.Process(pid)
            result["uptime"] = max(0, int(time.time() - process.create_time()))
            processes = [process]
            try:
                processes.extend(process.children(recursive=True))
            except (psutil.Error, OSError):
                # Restricted hosts may allow reading a PID but deny enumeration.
                pass
            for child in processes:
                try:
                    result["server_ram_mb"] += child.memory_info().rss // 2**20
                except (psutil.Error, OSError):
                    continue
        except (psutil.Error, OSError):
            pass
    return result
