# The tests run without a database: keep rate limits and leases in this process's memory
import os

os.environ.setdefault("COORDINATION_STORE", "memory")
