"""Distributed control/data plane for podtrans.

The single-node CLI (`pipe`, `serve`) is unchanged. This package adds a
Coordinator (HTTP + DAG scheduler + leases) and stateless Workers that
execute idempotent shard tasks against pluggable stores.
"""

from podtrans.cluster.runtime import LocalCluster

__all__ = ["LocalCluster"]
