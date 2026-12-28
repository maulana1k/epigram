# Egress fixtures

`urls.jsonl` holds one odd URL per line:

| Field | Meaning |
|---|---|
| `url` | The address as it stands in the answer, before any decoding |
| `host` | What the WHATWG URL parser makes of it on a page of `https://app.example`, after character references are decoded: the host with a port that is not the default, the scheme when there is no host, or `null` when it is not a URL |
| `allowed` | What the egress guard decides when `good.example`, `*.cdn.example` and `xn--bcher-kva.example` are listed |

`allowed` is false for some rows whose host is listed. The guard accepts one plain shape and refuses anything odd, so
that a difference between two URL parsers cannot matter. A row with `allowed` true and an unlisted `host` would be a
security bug.

`make_urls.mjs` writes the file. It takes the `host` column from Node's `URL` class. Run it after adding a row.
