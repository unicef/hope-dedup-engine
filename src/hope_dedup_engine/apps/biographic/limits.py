"""Bounds of the biographic run settings.

Free of Django imports, so the Constance settings fragment can use them too: the
program defaults, a program's own settings and a request's overrides share them.
"""

from typing import Final

MIN_DUPLICATE_SCORE: Final[float] = 0.0
# Far above any useful threshold; it only stops values (1e308, infinity) that make the search fail.
MAX_DUPLICATE_SCORE: Final[float] = 1000.0
MIN_MAX_HITS: Final[int] = 1
# Ten times HOPE's 100. A run holds up to `MSEARCH_CHUNK_SIZE` records' hits in memory at once,
# and Elasticsearch refuses a size above 10,000.
MAX_MAX_HITS: Final[int] = 1000
