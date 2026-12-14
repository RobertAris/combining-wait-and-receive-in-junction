"""Read the frozen client allocation for one physical service endpoint.

Example allocation.json (deadline_unix is UTC Unix time in whole seconds):

    {
      "version": 1,
      "client_boot_id": "12345678-9012-40ab-8cde-123456789abc",
      "service": ["10.20.30.40", 11211],
      "client_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
      "cpu_layouts": [[4, 6, 8, 10], [4, 6, 8, 10, 12, 14, 16, 18]],
      "deadline_unix": 1797000000,
      "target": "linux-reference"
    }

Each CPU list is ordered by shard ID. Use a separate manifest for the Linux
reference and Junction endpoints, and supply the same bytes to group.py and
metrics.py with --allocation. The optional target label describes provenance.
It and the diagnostic flag are independent of hardware validation. The digest
covers the exact file bytes, and the run records its selected layout in cpus.
Stage this module alongside group.py for a launch with --allocation.
The deadline must leave over 80 seconds at preparation and over 20 seconds
at launch and START, including the 12-second workload and its two-second drain.
"""

from dataclasses import dataclass
import hashlib
from ipaddress import IPv4Address
import json
import re
from uuid import UUID


CONNECTIONS = 1200
WARMUP_SECONDS = 4
TOTAL_SECONDS = 12
DRAIN_SECONDS = 2  # Match DRAIN_NS in usr_client.c.
PREPARE_RESERVE_SECONDS = 80
START_RESERVE_SECONDS = 20


def unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError('duplicate allocation field')
    return fields


@dataclass(frozen=True)
class Allocation:
    sha256: str
    client_boot_id: str
    service: tuple[str, int]
    client_sha256: str
    cpu_layouts: tuple[tuple[int, ...], ...]
    deadline_unix: int
    target: str | None

    def check_identity(self, boot, service, binary_sha256, cpus):
        if boot != self.client_boot_id:
            raise ValueError('allocation client boot mismatch')
        if (not isinstance(service, (list, tuple)) or tuple(service) != self.service
                or type(service[1]) is not int):
            raise ValueError('allocation service mismatch')
        if binary_sha256 != self.client_sha256:
            raise ValueError('allocation client executable digest mismatch')
        if (not isinstance(cpus, (list, tuple)) or any(type(cpu) is not int for cpu in cpus)
                or tuple(cpus) not in self.cpu_layouts):
            raise ValueError('allocation CPU layout mismatch')

    def check_deadline(self, timestamp, reserve=0):
        if type(timestamp) not in (float, int) or not 0 < timestamp < self.deadline_unix - reserve:
            raise ValueError('allocation deadline or reserved time exceeded')


def load_allocation(path):
    raw = path.read_bytes()
    fields = json.loads(raw, object_pairs_hook=unique_fields)
    required = {'version', 'client_boot_id', 'service', 'client_sha256', 'cpu_layouts', 'deadline_unix'}
    if not isinstance(fields, dict) or not required <= fields.keys() <= required | {'target'}:
        raise ValueError('invalid allocation fields')
    if type(fields['version']) is not int or fields['version'] != 1:
        raise ValueError('invalid allocation version')
    boot = fields['client_boot_id']
    if not isinstance(boot, str) or str(UUID(boot)) != boot:
        raise ValueError('invalid allocation client boot ID')
    service = fields['service']
    if (not isinstance(service, list) or len(service) != 2 or not isinstance(service[0], str)
            or type(service[1]) is not int or not 1 <= service[1] <= 65535):
        raise ValueError('invalid allocation service endpoint')
    IPv4Address(service[0])
    binary = fields['client_sha256']
    if not isinstance(binary, str) or re.fullmatch(r'[0-9a-f]{64}', binary) is None:
        raise ValueError('invalid allocation client executable SHA256')
    layouts = fields['cpu_layouts']
    if not isinstance(layouts, list) or not layouts:
        raise ValueError('allocation requires CPU layouts')
    for cpus in layouts:
        if (not isinstance(cpus, list) or not 1 <= len(cpus) <= CONNECTIONS
                or any(type(cpu) is not int or cpu < 0 for cpu in cpus) or len(set(cpus)) != len(cpus)):
            raise ValueError('invalid allocation CPU layout')
    layouts = tuple(map(tuple, layouts))
    if len(set(layouts)) != len(layouts):
        raise ValueError('duplicate allocation CPU layout')
    deadline = fields['deadline_unix']
    if type(deadline) is not int or deadline <= PREPARE_RESERVE_SECONDS:
        raise ValueError('invalid allocation deadline')
    target = fields.get('target')
    if 'target' in fields and (not isinstance(target, str) or not target.strip()):
        raise ValueError('invalid allocation target label')
    return Allocation(hashlib.sha256(raw).hexdigest(), boot, tuple(service), binary, layouts, deadline, target)


def check_plan_shape(plan, shard_count, warmup=WARMUP_SECONDS):
    args = plan['arguments']
    expected = {'sockets': CONNECTIONS, 'seconds': TOTAL_SECONDS, 'shards': shard_count}
    if (type(warmup) is not int or warmup != WARMUP_SECONDS
            or any(type(args.get(k)) is not int or args[k] != v for k, v in expected.items())):
        raise ValueError('allocation workload shape requires 4+8 seconds and 1200 sockets')
