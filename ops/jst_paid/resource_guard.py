"""Fail closed before API requests and each browser batch."""
import os
from pathlib import Path
from shutil import disk_usage


class HighLoad(RuntimeError):
    """Transient CPU pressure. All other safety failures remain fatal."""


def check_capacity(*, browser=False):
    memory = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        key, _, value = line.partition(':')
        memory[key] = int(value.split()[0])
    required = (1536 if browser else 1024) * 1024
    if memory['MemAvailable'] < required:
        raise RuntimeError('可用内存不足，暂停供销实付补查')
    if memory['SwapTotal'] and memory['SwapFree'] < memory['SwapTotal'] * 0.25:
        raise RuntimeError('交换空间紧张，暂停供销实付补查')
    if os.getloadavg()[0] >= (os.cpu_count() or 1):
        raise HighLoad('主机负载过高，暂停供销实付补查')
    if disk_usage('/var/lib/crm-jst-browser').free < 2 * 1024**3:
        raise RuntimeError('磁盘空间不足，暂停供销实付补查')
    if browser:
        group = Path('/proc/self/cgroup').read_text().strip()
        if not group.endswith(('/crm-jst-paid-export.service', '/crm-jst-paid-hourly.service', '/crm-jst-paid-probe.service', '/crm-jst-pricing-probe.service', '/crm-jst-pricing.service', '/crm-jst-history.service', '/crm-jst-profit.service', '/crm-jst-profit-backfill.service', '/crm-jst-profit-source.service', '/crm-jst-supply-prices.service')):
            raise RuntimeError('网页补查仅允许在受限的定时服务中运行')
        limit = Path('/sys/fs/cgroup') / group.split(':', 2)[-1].lstrip('/') / 'memory.max'
        cap = limit.read_text().strip()
        if not cap.isdigit() or not 0 < int(cap) <= 3 * 1024**3:
            raise RuntimeError('浏览器内存上限未生效，暂停补查')
