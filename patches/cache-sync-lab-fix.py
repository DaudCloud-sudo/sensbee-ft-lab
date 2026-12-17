"""Lab-only fix so SensBee's existing cache_sync feature can be tested at the pin (16 Dec finding).

At the pin, --features cache_sync (1) does not compile: two errors in state.rs, and (2) after that, hangs the server:
the relay worker loops on a blocking std::sync::mpsc receiver inside tokio::spawn, and #[actix_web::main] runs a
single-threaded runtime, so the HTTP server never accepts a connection. The fix moves that loop to its own OS thread.
Usage: python3 -I patches/cache-sync-lab-fix.py <checkout>
"""
import sys
from pathlib import Path

root = Path(sys.argv[1])
edits = {
    "sensor_mgmt/src/state.rs": [
        ("            cache,\n", "            cache: cache.clone(),\n"),
        ("sync: CacheSyncData::new(cache.clone(), pool.clone()),", "sync: CacheSyncData::new(cache.clone(), pool.clone()).into(),"),
    ],
    "sensor_mgmt/src/features/cache_sync.rs": [
        ("""        // Relay worker sends local sync events to postgres
        let arc_pool = pool.clone();
        tokio::spawn(async move {""", """        // Relay worker sends local sync events to postgres
        // LAB FIX: own OS thread, because `for e in rx` blocks and actix runs a single-threaded runtime.
        let arc_pool = pool.clone();
        let rt = tokio::runtime::Handle::current();
        std::thread::spawn(move || rt.block_on(async move {"""),
        ("""                    }
                }
            }
        });

        CacheSyncData {""", """                    }
                }
            }
        }));

        CacheSyncData {"""),
    ],
}
for name, pairs in edits.items():
    p = root / name
    s = p.read_text()
    for old, new in pairs:
        if s.count(old) != 1:
            sys.exit(f"{name}: expected exactly one match for {old[:60]!r}")
        s = s.replace(old, new)
    p.write_text(s)
print("cache-sync lab fix applied")
