"""Known-data round trip, followed separately by the former small size probes."""
from common import cli, connect, emit, encode, fixture, parser, reading


def execute(args):
    legacy = args.mode == "old-sizes"
    sizes = (255, 256, 257) if legacy else (None,)
    api = connect(args, args.mode, posts=len(sizes), workers=1)
    ok = True
    with fixture(api) as sensor:
        emit(kind="expected", rows=[reading(n) for n in range(len(sizes))])
        for n, size in enumerate(sizes):
            body = encode([reading(n)])
            result = sensor.send(body.ljust(size, b" ") if size else body)
            emit(kind="post", expected_status=200, **result)
            ok = result["status"] == 200 and ok
        rows = sensor.rows(range(len(sizes)))
        emit(kind="get", **rows)
    api.check()
    return ok and rows["exact"]


p = parser(__doc__)
p.add_argument("mode", choices=["known", "old-sizes"])
if __name__ == "__main__":
    raise SystemExit(cli(p, execute))
