"""Check exact HTTP payload bytes and independent valid JSON batches."""
from common import cli, connect, emit, encode, fixture, parser, reading


def execute(args):
    if not 128 <= args.limit_bytes <= 1048576:
        raise RuntimeError("body limit must be between 128 and 1048576 bytes")
    api = connect(args, "payload-boundary", posts=8, workers=1)
    with fixture(api) as f:
        expected_sequences = []
        ok = True
        limit = args.limit_bytes
        for index, size in enumerate([limit - 1, limit, limit + 1] * 2):
            data = encode([reading(index)]).ljust(size, b" ")
            assert len(data) == size
            result = f.send(data)
            expected_status = 200 if size <= limit else 413
            match = result["status"] == expected_status
            if expected_status == 200:
                expected_sequences.append(index)
            emit(kind="payload_probe", sequence=index, body_bytes=size, expected_status=expected_status,
                 assertion=match, **result)
            ok &= match
        rows = [reading(n) for n in range(100, 164)]
        split = next((n for n in range(2, 9) if len(encode(rows[:n])) > limit), 8)
        for index, selected in enumerate((rows[:split - 1], rows[:split])):
            seqs = [row["sequence"] for row in selected]
            if index:
                selected = [reading(n + 100) for n in seqs]
                seqs = [row["sequence"] for row in selected]
            data = encode(selected)
            if index and len(data) <= limit:
                data = data.ljust(limit + 1, b" ")
            expected_status = 200 if len(data) <= limit else 413
            assert expected_status == (200, 413)[index]
            result = f.send(data)
            match = result["status"] == expected_status
            if expected_status == 200:
                expected_sequences.extend(seqs)
            emit(kind="batch_probe", sequences=seqs, body_bytes=len(data), expected_status=expected_status,
                 assertion=match, **result)
            ok &= match
        check = f.rows(expected_sequences)
        emit(kind="readback", **check)
    api.check()
    return ok and check["exact"]


p = parser(__doc__)
p.add_argument("--limit-bytes", type=int, metavar="128..1048576", default=256)
if __name__ == "__main__":
    raise SystemExit(cli(p, execute))
